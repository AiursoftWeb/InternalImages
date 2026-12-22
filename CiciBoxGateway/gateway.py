#!/usr/bin/env python3
"""Standalone ESPHome Voice Assistant Gateway for CiciBox (zero Home Assistant dependency).

Features:
- Connects directly to ESP32-S3-BOX-3 (ESPHome Native API :6053) with auto-reconnect.
- Local WebRTC VAD end-of-speech detection on 16kHz PCM microphone stream.
- End-to-end streaming pipeline:
    Wyoming STT -> LightHappier /v1 SSE (stream: true) -> sentence chunker
    -> Wyoming Matcha-zh-en TTS (~0.08s/sentence) -> persistent ffmpeg 48kHz mono FLAC pipe
    -> HTTP chunked stream to BOX-3 (begins speaking as soon as sentence #1 is ready!).
- LAN HTTP control API: /health, /audio/{id}.flac, /api/announce, /api/stop, /api/volume.
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import io
import json
import logging
import os
import re
import signal
import time
import uuid
import wave
from typing import Any, AsyncIterator

import aiohttp
from aiohttp import web
import webrtcvad
from aioesphomeapi import (
    APIClient,
    MediaPlayerCommand,
    MediaPlayerInfo,
    ReconnectLogic,
    VoiceAssistantAudioSettings,
    VoiceAssistantEventType,
)

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
LOG = logging.getLogger("cicibox-gateway")

WYOMING_VERSION = "1.5.4"
VAD_SAMPLE_RATE = 16000
VAD_FRAME_MS = 30
VAD_FRAME_BYTES = VAD_SAMPLE_RATE * 2 * VAD_FRAME_MS // 1000  # 960 bytes


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return max(minimum, int(raw.strip()))


def env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return max(minimum, float(raw.strip()))


def pcm_to_wav_bytes(pcm: bytes, rate: int = 16000, width: int = 2, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


async def pcm_to_flac_48k_bytes(pcm: bytes, rate: int = 16000, width: int = 2, channels: int = 1) -> bytes:
    """Transcode raw signed PCM to 48kHz 16-bit mono FLAC matching ESPHome BOX-3 announcement_pipeline."""
    if not pcm:
        return b""
    sample_fmt = {1: "u8", 2: "s16le", 4: "s32le"}.get(width, "s16le")
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        sample_fmt,
        "-ar",
        str(rate),
        "-ac",
        str(channels),
        "-i",
        "pipe:0",
        "-ar",
        "48000",
        "-ac",
        "1",
        "-sample_fmt",
        "s16",
        "-compression_level",
        "0",
        "-f",
        "flac",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate(pcm)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg flac transcode failed ({proc.returncode}): {err.decode(errors='replace')}")
    return out


class SentenceStreamSplitter:
    """Incrementally splits streamed LLM text deltas into speakable sentences."""

    _HARD_BREAK = re.compile(r"[。！？!?；;\n]")
    _SOFT_BREAK = re.compile(r"[，,、：:]")
    _MEANINGFUL = re.compile(r"[\w\u4e00-\u9fff]", re.UNICODE)

    def __init__(self, soft_break_chars: int = 48, hard_limit_chars: int = 120) -> None:
        self.soft_break_chars = soft_break_chars
        self.hard_limit_chars = hard_limit_chars
        self._buf = ""
        self._in_code_block = False

    def _clean_candidate(self, text: str) -> str:
        s = text.strip()
        if not s or not self._MEANINGFUL.search(s):
            return ""
        return s

    def feed(self, delta: str) -> list[str]:
        if not delta:
            return []
        self._buf += delta
        emitted: list[str] = []

        while True:
            # Handle fenced markdown code blocks cleanly (skip speaking raw code)
            fence_idx = self._buf.find("```")
            if self._in_code_block:
                if fence_idx == -1:
                    self._buf = ""
                    break
                self._buf = self._buf[fence_idx + 3 :]
                self._in_code_block = False
                continue
            if fence_idx != -1:
                before = self._buf[:fence_idx]
                self._buf = self._buf[fence_idx + 3 :]
                self._in_code_block = True
                cleaned = self._clean_candidate(before)
                if cleaned:
                    emitted.append(cleaned)
                continue

            m = self._HARD_BREAK.search(self._buf)
            if m is not None:
                cut = m.end()
                piece = self._buf[:cut]
                self._buf = self._buf[cut:]
                cleaned = self._clean_candidate(piece)
                if cleaned:
                    emitted.append(cleaned)
                continue

            if len(self._buf) >= self.soft_break_chars:
                # Look for the last soft punctuation break within the current buffer
                soft_matches = list(self._SOFT_BREAK.finditer(self._buf))
                if soft_matches:
                    cut = soft_matches[-1].end()
                    piece = self._buf[:cut]
                    self._buf = self._buf[cut:]
                    cleaned = self._clean_candidate(piece)
                    if cleaned:
                        emitted.append(cleaned)
                    continue

            if len(self._buf) >= self.hard_limit_chars:
                piece = self._buf[: self.hard_limit_chars]
                self._buf = self._buf[self.hard_limit_chars :]
                cleaned = self._clean_candidate(piece)
                if cleaned:
                    emitted.append(cleaned)
                continue

            break
        return emitted

    def flush(self) -> list[str]:
        if self._in_code_block:
            self._buf = ""
            return []
        cleaned = self._clean_candidate(self._buf)
        self._buf = ""
        return [cleaned] if cleaned else []


@dataclasses.dataclass
class GatewayConfig:
    esphome_host: str = ""
    esphome_port: int = 6053
    esphome_password: str = ""
    esphome_noise_psk: str = ""

    http_host: str = "0.0.0.0"
    http_port: int = 10401
    public_http_base_url: str = ""
    control_api_token: str = ""

    wyoming_stt_host: str = "wyoming-bridge_app"
    wyoming_stt_port: int = 10400
    stt_language: str = "zh"
    stt_timeout_seconds: float = 60.0

    wyoming_tts_host: str = ""
    wyoming_tts_port: int = 10400
    tts_voice: str = "matcha-zh-en"
    tts_timeout_seconds: float = 90.0

    llm_base_url: str = "http://lighthappier_app:5000/v1"
    llm_api_key: str = ""
    llm_model: str = "default"
    llm_system_prompt: str = ""
    llm_timeout_seconds: float = 120.0
    enable_streaming_tts: bool = True
    stream_sentence_pause_ms: int = 120
    stream_trailing_silence_ms: int = 700
    stream_keepalive_seconds: float = 1.5

    vad_aggressiveness: int = 2
    vad_min_speech_ms: int = 240
    vad_silence_timeout_ms: int = 900
    vad_no_speech_timeout_ms: int = 6000
    vad_max_recording_ms: int = 20000

    audio_cache_max_items: int = 16
    audio_cache_ttl_seconds: float = 300.0
    default_volume: float | None = None

    @classmethod
    def from_env(cls) -> "GatewayConfig":
        stt_host = os.environ.get("WYOMING_STT_HOST", "wyoming-bridge_app").strip() or "wyoming-bridge_app"
        tts_host = os.environ.get("WYOMING_TTS_HOST", "").strip() or stt_host
        tts_port = env_int("WYOMING_TTS_PORT", env_int("WYOMING_STT_PORT", 10400, 1), 1)
        default_vol_raw = os.environ.get("DEFAULT_VOLUME", "").strip()
        default_vol = float(default_vol_raw) if default_vol_raw else None
        return cls(
            esphome_host=os.environ.get("ESPHOME_HOST", "").strip(),
            esphome_port=env_int("ESPHOME_PORT", 6053, 1),
            esphome_password=os.environ.get("ESPHOME_PASSWORD", "").strip(),
            esphome_noise_psk=os.environ.get("ESPHOME_NOISE_PSK", "").strip(),
            http_host=os.environ.get("HTTP_HOST", "0.0.0.0").strip() or "0.0.0.0",
            http_port=env_int("HTTP_PORT", 10401, 1),
            public_http_base_url=os.environ.get("PUBLIC_HTTP_BASE_URL", "").strip().rstrip("/"),
            control_api_token=os.environ.get("CONTROL_API_TOKEN", "").strip(),
            wyoming_stt_host=stt_host,
            wyoming_stt_port=env_int("WYOMING_STT_PORT", 10400, 1),
            stt_language=os.environ.get("STT_LANGUAGE", "zh").strip() or "zh",
            stt_timeout_seconds=env_float("STT_TIMEOUT_SECONDS", 60.0, 1.0),
            wyoming_tts_host=tts_host,
            wyoming_tts_port=tts_port,
            tts_voice=os.environ.get("TTS_VOICE", "matcha-zh-en").strip() or "matcha-zh-en",
            tts_timeout_seconds=env_float("TTS_TIMEOUT_SECONDS", 90.0, 1.0),
            llm_base_url=os.environ.get("LLM_BASE_URL", "http://lighthappier_app:5000/v1").strip().rstrip("/"),
            llm_api_key=os.environ.get("LLM_API_KEY", "").strip(),
            llm_model=os.environ.get("LLM_MODEL", "default").strip() or "default",
            llm_system_prompt=os.environ.get("LLM_SYSTEM_PROMPT", "").strip(),
            llm_timeout_seconds=env_float("LLM_TIMEOUT_SECONDS", 120.0, 5.0),
            enable_streaming_tts=env_bool("ENABLE_STREAMING_TTS", True),
            stream_sentence_pause_ms=env_int("STREAM_SENTENCE_PAUSE_MS", 120, 0),
            stream_trailing_silence_ms=env_int("STREAM_TRAILING_SILENCE_MS", 700, 0),
            stream_keepalive_seconds=env_float("STREAM_KEEPALIVE_SECONDS", 1.5, 0.2),
            vad_aggressiveness=min(3, env_int("VAD_AGGRESSIVENESS", 2, 0)),
            vad_min_speech_ms=env_int("VAD_MIN_SPEECH_MS", 240, 30),
            vad_silence_timeout_ms=env_int("VAD_SILENCE_TIMEOUT_MS", 900, 150),
            vad_no_speech_timeout_ms=env_int("VAD_NO_SPEECH_TIMEOUT_MS", 6000, 1000),
            vad_max_recording_ms=env_int("VAD_MAX_RECORDING_MS", 20000, 2000),
            audio_cache_max_items=env_int("AUDIO_CACHE_MAX_ITEMS", 16, 2),
            audio_cache_ttl_seconds=env_float("AUDIO_CACHE_TTL_SECONDS", 300.0, 10.0),
            default_volume=default_vol,
        )


class SpeechEndpointDetector:
    """Frame-by-frame WebRTC VAD endpoint detector for 16kHz 16-bit mono PCM."""

    def __init__(
        self,
        aggressiveness: int = 2,
        min_speech_ms: int = 240,
        silence_timeout_ms: int = 900,
        no_speech_timeout_ms: int = 6000,
        max_recording_ms: int = 20000,
    ) -> None:
        self._vad = webrtcvad.Vad(aggressiveness)
        self.min_speech_ms = min_speech_ms
        self.silence_timeout_ms = silence_timeout_ms
        self.no_speech_timeout_ms = no_speech_timeout_ms
        self.max_recording_ms = max_recording_ms
        self._pending = bytearray()
        self.total_ms = 0
        self.speech_ms = 0
        self.silence_after_speech_ms = 0
        self.speech_detected = False

    def feed(self, pcm: bytes) -> str | None:
        if pcm:
            self._pending.extend(pcm)
        while len(self._pending) >= VAD_FRAME_BYTES:
            frame = bytes(self._pending[:VAD_FRAME_BYTES])
            del self._pending[:VAD_FRAME_BYTES]
            self.total_ms += VAD_FRAME_MS
            is_speech = self._vad.is_speech(frame, VAD_SAMPLE_RATE)
            if is_speech:
                self.speech_ms += VAD_FRAME_MS
                self.silence_after_speech_ms = 0
                if self.speech_ms >= self.min_speech_ms:
                    self.speech_detected = True
            else:
                if self.speech_detected:
                    self.silence_after_speech_ms += VAD_FRAME_MS

            if self.speech_detected and self.silence_after_speech_ms >= self.silence_timeout_ms:
                return "speech_end"
            if not self.speech_detected and self.total_ms >= self.no_speech_timeout_ms:
                return "no_speech"
            if self.total_ms >= self.max_recording_ms:
                return "max_duration"
        return None


async def _write_wyoming(
    writer: asyncio.StreamWriter,
    event_type: str,
    data: dict[str, Any] | None = None,
    payload: bytes | None = None,
) -> None:
    header: dict[str, Any] = {"type": event_type, "version": WYOMING_VERSION}
    data_bytes = b""
    if data:
        data_bytes = json.dumps(data, ensure_ascii=False).encode("utf-8")
        header["data_length"] = len(data_bytes)
    if payload:
        header["payload_length"] = len(payload)
    writer.write((json.dumps(header, ensure_ascii=False) + "\n").encode("utf-8"))
    if data_bytes:
        writer.write(data_bytes)
    if payload:
        writer.write(payload)
    await writer.drain()


async def _read_wyoming(reader: asyncio.StreamReader) -> tuple[str, dict[str, Any], bytes]:
    line = await reader.readline()
    if not line:
        raise EOFError("Wyoming connection closed")
    header = json.loads(line.decode("utf-8"))
    data = dict(header.get("data") or {})
    data_len = int(header.get("data_length") or 0)
    if data_len > 0:
        extra = json.loads((await reader.readexactly(data_len)).decode("utf-8"))
        if isinstance(extra, dict):
            data.update(extra)
    payload_len = int(header.get("payload_length") or 0)
    payload = await reader.readexactly(payload_len) if payload_len > 0 else b""
    return str(header["type"]), data, payload


class PipelineClients:
    """Async clients for Wyoming STT, OpenAI-compatible SSE LLM (LightHappier), and Wyoming TTS."""

    def __init__(self, cfg: GatewayConfig) -> None:
        self.cfg = cfg

    async def transcribe(self, pcm: bytes) -> str:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.cfg.wyoming_stt_host, self.cfg.wyoming_stt_port),
            timeout=10.0,
        )
        try:
            fmt = {"rate": 16000, "width": 2, "channels": 1}
            await _write_wyoming(writer, "transcribe", {"language": self.cfg.stt_language})
            await _write_wyoming(writer, "audio-start", fmt)
            chunk_size = 4096
            for offset in range(0, len(pcm), chunk_size):
                await _write_wyoming(writer, "audio-chunk", fmt, pcm[offset : offset + chunk_size])
            await _write_wyoming(writer, "audio-stop")

            ev_type, data, _ = await asyncio.wait_for(
                _read_wyoming(reader), timeout=self.cfg.stt_timeout_seconds
            )
            if ev_type == "transcript":
                return str(data.get("text") or "").strip()
            if ev_type == "error":
                raise RuntimeError(f"Wyoming STT error: {data.get('text', data)}")
            raise RuntimeError(f"Unexpected Wyoming STT event: {ev_type}")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    def _build_chat_messages(self, user_text: str) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = []
        if self.cfg.llm_system_prompt:
            messages.append({"role": "system", "content": self.cfg.llm_system_prompt})
        messages.append({"role": "user", "content": user_text})
        return messages

    def _llm_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.cfg.llm_api_key:
            headers["Authorization"] = f"Bearer {self.cfg.llm_api_key}"
        return headers

    async def chat(self, user_text: str) -> str:
        url = f"{self.cfg.llm_base_url}/chat/completions"
        timeout = aiohttp.ClientTimeout(total=self.cfg.llm_timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                url,
                headers=self._llm_headers(),
                json={"model": self.cfg.llm_model, "messages": self._build_chat_messages(user_text), "stream": False},
            ) as resp:
                raw = await resp.text()
                if resp.status >= 400:
                    raise RuntimeError(f"LLM HTTP {resp.status}: {raw[:300]}")
                parsed = json.loads(raw)
        choices = parsed.get("choices") or []
        if not choices:
            return ""
        return str(choices[0].get("message", {}).get("content", "") or "").strip()

    async def chat_stream(self, user_text: str) -> AsyncIterator[str]:
        """Stream incremental text deltas from OpenAI-compatible SSE /chat/completions."""
        url = f"{self.cfg.llm_base_url}/chat/completions"
        timeout = aiohttp.ClientTimeout(total=self.cfg.llm_timeout_seconds, sock_read=self.cfg.llm_timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                url,
                headers={**self._llm_headers(), "Accept": "text/event-stream"},
                json={"model": self.cfg.llm_model, "messages": self._build_chat_messages(user_text), "stream": True},
            ) as resp:
                if resp.status >= 400:
                    raw = await resp.text()
                    raise RuntimeError(f"LLM SSE HTTP {resp.status}: {raw[:300]}")

                # Fallback if upstream ignores stream=true and returns plain JSON
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype:
                    parsed = json.loads(await resp.text())
                    choices = parsed.get("choices") or []
                    if choices:
                        content = str(choices[0].get("message", {}).get("content", "") or "")
                        if content:
                            yield content
                    return

                buf = ""
                async for raw_chunk in resp.content.iter_any():
                    buf += raw_chunk.decode("utf-8", errors="replace")
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        line = line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            return
                        try:
                            obj = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        choices = obj.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        content = delta.get("content")
                        if content:
                            yield str(content)

    async def synthesize_pcm(self, text: str, voice: str | None = None) -> tuple[int, int, int, bytes]:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.cfg.wyoming_tts_host, self.cfg.wyoming_tts_port),
            timeout=10.0,
        )
        try:
            chosen_voice = (voice or "").strip() or self.cfg.tts_voice
            await _write_wyoming(
                writer,
                "synthesize",
                {"text": text, "voice": {"name": chosen_voice}},
            )
            rate, width, channels = 16000, 2, 1
            pcm_buf = bytearray()
            deadline = time.monotonic() + self.cfg.tts_timeout_seconds
            while True:
                remaining = max(1.0, deadline - time.monotonic())
                ev_type, data, payload = await asyncio.wait_for(_read_wyoming(reader), timeout=remaining)
                if ev_type == "audio-start":
                    rate = int(data.get("rate") or 16000)
                    width = int(data.get("width") or 2)
                    channels = int(data.get("channels") or 1)
                elif ev_type == "audio-chunk":
                    if payload:
                        pcm_buf.extend(payload)
                elif ev_type == "audio-stop":
                    break
                elif ev_type == "error":
                    raise RuntimeError(f"Wyoming TTS error: {data.get('text', data)}")
            return rate, width, channels, bytes(pcm_buf)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def synthesize_flac(self, text: str, voice: str | None = None) -> bytes:
        rate, width, channels, pcm = await self.synthesize_pcm(text, voice=voice)
        if pcm and self.cfg.stream_trailing_silence_ms > 0:
            pad_bytes = rate * width * channels * self.cfg.stream_trailing_silence_ms // 1000
            pcm = pcm + (b"\x00" * pad_bytes)
        return await pcm_to_flac_48k_bytes(pcm, rate=rate, width=width, channels=channels)


class LiveAudioStream:
    """Append-only replayable byte stream for HTTP chunked FLAC delivery to ESPHome."""

    def __init__(self) -> None:
        self._chunks: list[bytes] = []
        self.total_bytes = 0
        self.done = False
        self.first_byte_event = asyncio.Event()
        self._cond = asyncio.Condition()

    async def push(self, chunk: bytes) -> None:
        if not chunk:
            return
        async with self._cond:
            self._chunks.append(chunk)
            self.total_bytes += len(chunk)
            self.first_byte_event.set()
            self._cond.notify_all()

    async def finish(self) -> None:
        async with self._cond:
            self.done = True
            self.first_byte_event.set()
            self._cond.notify_all()

    async def iter_chunks(self) -> AsyncIterator[bytes]:
        idx = 0
        while True:
            async with self._cond:
                while idx >= len(self._chunks) and not self.done:
                    await self._cond.wait()
                if idx < len(self._chunks):
                    chunk = self._chunks[idx]
                    idx += 1
                elif self.done:
                    return
                else:
                    continue
            yield chunk


class LiveFlacEncoder:
    """Persistent ffmpeg subprocess encoding incremental PCM segments into one continuous 48kHz mono FLAC stream."""

    def __init__(self, stream: LiveAudioStream, rate: int = 16000, width: int = 2, channels: int = 1) -> None:
        self.stream = stream
        self.rate = rate
        self.width = width
        self.channels = channels
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._closed = False

    async def start(self) -> None:
        sample_fmt = {1: "u8", 2: "s16le", 4: "s32le"}.get(self.width, "s16le")
        self._proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-probesize",
            "32",
            "-analyzeduration",
            "0",
            "-fflags",
            "+nobuffer",
            "-f",
            sample_fmt,
            "-ar",
            str(self.rate),
            "-ac",
            str(self.channels),
            "-i",
            "pipe:0",
            "-ar",
            "48000",
            "-ac",
            "1",
            "-sample_fmt",
            "s16",
            "-compression_level",
            "0",
            "-frame_size",
            "1152",
            "-flush_packets",
            "1",
            "-avioflags",
            "direct",
            "-f",
            "flac",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._reader_task = asyncio.create_task(self._pump_stdout())

    async def _pump_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                data = await self._proc.stdout.read(4096)
                if not data:
                    break
                await self.stream.push(data)
        finally:
            await self.stream.finish()

    async def write_pcm(self, pcm: bytes) -> None:
        if self._closed or not pcm or self._proc is None or self._proc.stdin is None:
            return
        self._proc.stdin.write(pcm)
        await self._proc.stdin.drain()

    async def write_silence_ms(self, ms: int) -> None:
        if ms <= 0:
            return
        nbytes = self.rate * self.width * self.channels * ms // 1000
        await self.write_pcm(b"\x00" * nbytes)

    async def finish(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._proc is not None:
            if self._proc.stdin is not None:
                try:
                    self._proc.stdin.close()
                except Exception:
                    pass
            if self._reader_task is not None:
                await self._reader_task
            await self._proc.wait()
        else:
            await self.stream.finish()

    async def abort(self) -> None:
        self._closed = True
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.kill()
            except Exception:
                pass
            try:
                await self._proc.wait()
            except Exception:
                pass
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
        await self.stream.finish()


class AudioStore:
    """In-memory bounded TTL cache for static FLAC blobs and live streaming FLAC sessions."""

    def __init__(self, max_items: int = 16, ttl_seconds: float = 300.0) -> None:
        self.max_items = max_items
        self.ttl_seconds = ttl_seconds
        self._items: collections.OrderedDict[str, tuple[float, bytes | LiveAudioStream]] = collections.OrderedDict()

    def put(self, item: bytes | LiveAudioStream) -> str:
        self._prune()
        audio_id = uuid.uuid4().hex
        self._items[audio_id] = (time.monotonic(), item)
        while len(self._items) > self.max_items:
            self._items.popitem(last=False)
        return audio_id

    def get(self, audio_id: str) -> bytes | LiveAudioStream | None:
        self._prune()
        entry = self._items.get(audio_id)
        return entry[1] if entry is not None else None

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [k for k, (ts, _) in self._items.items() if now - ts > self.ttl_seconds]
        for k in expired:
            self._items.pop(k, None)


@dataclasses.dataclass
class VoiceTurn:
    turn_id: str
    conversation_id: str
    wake_word_phrase: str | None
    vad: SpeechEndpointDetector
    started_at: float = dataclasses.field(default_factory=time.monotonic)
    pcm: bytearray = dataclasses.field(default_factory=bytearray)
    recording_ended: bool = False
    aborted: bool = False
    process_task: asyncio.Task[None] | None = None
    watchdog_task: asyncio.Task[None] | None = None
    live_encoder: LiveFlacEncoder | None = None


class CiciBoxGateway:
    """Manages ESPHome Native API connection, streaming voice turns, and HTTP audio/control endpoints."""

    def __init__(
        self,
        cfg: GatewayConfig,
        pipeline: PipelineClients | None = None,
        client: APIClient | None = None,
    ) -> None:
        self.cfg = cfg
        self.pipeline = pipeline or PipelineClients(cfg)
        self.audio_store = AudioStore(cfg.audio_cache_max_items, cfg.audio_cache_ttl_seconds)
        self.client: APIClient | None = client
        self._unsub_va: Any = None
        self.connected = False
        self.device_name: str = ""
        self.media_player_key: int | None = None
        self._active_turn: VoiceTurn | None = None
        self._last_turn_summary: dict[str, Any] = {}

    def _send_va_event(self, event_type: VoiceAssistantEventType, data: dict[str, str] | None = None) -> None:
        if self.client is not None and self.connected:
            self.client.send_voice_assistant_event(event_type, data or {})

    async def on_connect(self) -> None:
        assert self.client is not None
        self.connected = True
        info = await self.client.device_info()
        self.device_name = info.name
        entities, _ = await self.client.list_entities_services()
        self.media_player_key = None
        for ent in entities:
            if isinstance(ent, MediaPlayerInfo):
                self.media_player_key = ent.key
                break
        if self.cfg.default_volume is not None and self.media_player_key is not None:
            self.client.media_player_command(self.media_player_key, volume=self.cfg.default_volume)
        self._unsub_va = self.client.subscribe_voice_assistant(
            handle_start=self.handle_start,
            handle_stop=self.handle_stop,
            handle_audio=self.handle_audio,
            handle_announcement_finished=self.handle_announcement_finished,
        )
        LOG.info(
            "Connected to ESPHome device %s (%s:%d), media_player_key=%s, streaming_tts=%s",
            self.device_name,
            self.cfg.esphome_host,
            self.cfg.esphome_port,
            self.media_player_key,
            self.cfg.enable_streaming_tts,
        )

    async def on_disconnect(self, expected_disconnect: bool) -> None:
        self.connected = False
        if self._unsub_va is not None:
            try:
                self._unsub_va()
            except Exception:
                pass
            self._unsub_va = None
        self._cancel_active_turn("disconnected")
        LOG.warning("Disconnected from ESPHome device (expected=%s)", expected_disconnect)

    def _cancel_active_turn(self, reason: str) -> None:
        turn = self._active_turn
        if turn is None:
            return
        turn.aborted = True
        turn.recording_ended = True
        if turn.watchdog_task and not turn.watchdog_task.done():
            turn.watchdog_task.cancel()
        if turn.process_task and not turn.process_task.done():
            turn.process_task.cancel()
        if turn.live_encoder is not None:
            asyncio.create_task(turn.live_encoder.abort())
        self._active_turn = None
        LOG.info("Cancelled active voice turn %s (%s)", turn.turn_id, reason)

    async def handle_start(
        self,
        conversation_id: str,
        flags: int,
        audio_settings: VoiceAssistantAudioSettings,
        wake_word_phrase: str | None,
    ) -> int:
        if self._active_turn is not None:
            self._cancel_active_turn("superseded")

        turn_id = uuid.uuid4().hex[:8]
        conv_id = conversation_id or uuid.uuid4().hex
        vad = SpeechEndpointDetector(
            aggressiveness=self.cfg.vad_aggressiveness,
            min_speech_ms=self.cfg.vad_min_speech_ms,
            silence_timeout_ms=self.cfg.vad_silence_timeout_ms,
            no_speech_timeout_ms=self.cfg.vad_no_speech_timeout_ms,
            max_recording_ms=self.cfg.vad_max_recording_ms,
        )
        turn = VoiceTurn(
            turn_id=turn_id,
            conversation_id=conv_id,
            wake_word_phrase=wake_word_phrase,
            vad=vad,
        )
        self._active_turn = turn
        turn.watchdog_task = asyncio.create_task(self._recording_watchdog(turn))

        LOG.info("Turn %s started (wake_word=%r, flags=%d)", turn.turn_id, wake_word_phrase, flags)
        self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_RUN_START, {"conversation_id": conv_id})
        self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_STT_START, {})
        self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_START, {})
        return 0

    async def _recording_watchdog(self, turn: VoiceTurn) -> None:
        try:
            max_wall_s = (self.cfg.vad_max_recording_ms / 1000.0) + 2.0
            await asyncio.sleep(max_wall_s)
            if not turn.recording_ended and not turn.aborted:
                LOG.warning("Turn %s hit wall-clock recording watchdog", turn.turn_id)
                self._finish_recording(turn, "watchdog")
        except asyncio.CancelledError:
            return

    async def handle_audio(self, data: bytes, data2: bytes = b"") -> None:
        turn = self._active_turn
        if turn is None or turn.recording_ended or turn.aborted or not data:
            return
        turn.pcm.extend(data)
        decision = turn.vad.feed(data)
        if decision is not None:
            self._finish_recording(turn, decision)

    async def handle_stop(self, abort: bool) -> None:
        turn = self._active_turn
        if turn is None:
            return
        if abort:
            self._cancel_active_turn("device_abort")
            return
        if not turn.recording_ended:
            self._finish_recording(turn, "device_audio_end")

    async def handle_announcement_finished(self, finished: Any) -> None:
        LOG.info("Announcement finished on device: %s", finished)

    def _finish_recording(self, turn: VoiceTurn, reason: str) -> None:
        if turn.recording_ended:
            return
        turn.recording_ended = True
        if turn.watchdog_task and not turn.watchdog_task.done():
            turn.watchdog_task.cancel()
        LOG.info(
            "Turn %s recording ended (%s, total=%dms, speech=%dms, bytes=%d)",
            turn.turn_id,
            reason,
            turn.vad.total_ms,
            turn.vad.speech_ms,
            len(turn.pcm),
        )
        self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_STT_VAD_END, {})
        turn.process_task = asyncio.create_task(self._process_turn(turn, reason))

    async def _run_streaming_reply(self, turn: VoiceTurn, transcript: str, t_turn_start: float, stt_s: float) -> None:
        """Stream LLM SSE -> sentence splitter -> Wyoming Matcha TTS -> live 48kHz FLAC HTTP stream."""
        t_llm_start = time.monotonic()
        splitter = SentenceStreamSplitter()
        sentence_queue: asyncio.Queue[str | None] = asyncio.Queue()
        full_reply_parts: list[str] = []
        first_token_s: float | None = None

        async def _llm_producer() -> None:
            nonlocal first_token_s
            try:
                async for delta in self.pipeline.chat_stream(transcript):
                    if turn.aborted:
                        return
                    if first_token_s is None:
                        first_token_s = time.monotonic() - t_llm_start
                        LOG.info("Turn %s first LLM SSE token at +%.2fs", turn.turn_id, first_token_s)
                    full_reply_parts.append(delta)
                    for sentence in splitter.feed(delta):
                        await sentence_queue.put(sentence)
                for sentence in splitter.flush():
                    await sentence_queue.put(sentence)
            finally:
                await sentence_queue.put(None)

        producer_task = asyncio.create_task(_llm_producer())
        live_stream: LiveAudioStream | None = None
        encoder: LiveFlacEncoder | None = None
        announced = False
        sentence_count = 0
        first_audio_s: float | None = None
        audio_url = ""

        try:
            while True:
                if turn.aborted:
                    return
                try:
                    # Wait for next sentence; if stream already started, emit tiny keepalive silence on pauses
                    wait_timeout = self.cfg.stream_keepalive_seconds if announced else self.cfg.llm_timeout_seconds
                    sentence = await asyncio.wait_for(sentence_queue.get(), timeout=wait_timeout)
                except asyncio.TimeoutError:
                    if announced and encoder is not None:
                        await encoder.write_silence_ms(120)
                        continue
                    raise TimeoutError("Timed out waiting for first LLM sentence")

                if sentence is None:
                    break

                t_seg = time.monotonic()
                rate, width, channels, pcm = await self.pipeline.synthesize_pcm(sentence)
                if turn.aborted:
                    return
                if not pcm:
                    continue

                sentence_count += 1
                LOG.info(
                    "Turn %s stream seg #%d TTS %.2fs (%d chars -> %d PCM bytes): %s",
                    turn.turn_id,
                    sentence_count,
                    time.monotonic() - t_seg,
                    len(sentence),
                    len(pcm),
                    sentence[:60],
                )

                if encoder is None:
                    live_stream = LiveAudioStream()
                    encoder = LiveFlacEncoder(live_stream, rate=rate, width=width, channels=channels)
                    turn.live_encoder = encoder
                    await encoder.start()

                await encoder.write_pcm(pcm)
                if self.cfg.stream_sentence_pause_ms > 0:
                    await encoder.write_silence_ms(self.cfg.stream_sentence_pause_ms)

                if not announced and live_stream is not None:
                    # Wait briefly until ffmpeg outputs the fLaC header + initial frames
                    await asyncio.wait_for(live_stream.first_byte_event.wait(), timeout=5.0)
                    audio_id = self.audio_store.put(live_stream)
                    audio_url = f"{self.cfg.public_http_base_url}/audio/{audio_id}.flac"
                    first_audio_s = time.monotonic() - t_llm_start
                    LOG.info(
                        "Turn %s FIRST AUDIO READY at +%.2fs (after STT) -> %s",
                        turn.turn_id,
                        first_audio_s,
                        audio_url,
                    )
                    self._send_va_event(
                        VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_END,
                        {"conversation_id": turn.conversation_id},
                    )
                    self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_TTS_START, {"text": sentence})
                    self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_TTS_END, {"url": audio_url})
                    self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, {})
                    announced = True

            # Wait for LLM producer to surface any exception cleanly
            await producer_task
            if encoder is not None:
                if self.cfg.stream_trailing_silence_ms > 0:
                    await encoder.write_silence_ms(self.cfg.stream_trailing_silence_ms)
                await encoder.finish()

            if not announced:
                self._send_va_event(
                    VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_END,
                    {"conversation_id": turn.conversation_id},
                )
                self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, {})

            full_reply = "".join(full_reply_parts).strip()
            total_s = time.monotonic() - t_turn_start
            LOG.info(
                "Turn %s stream complete: %d segs, %d chars, first_token=%.2fs, first_audio=%.2fs, total=%.2fs, flac=%dB",
                turn.turn_id,
                sentence_count,
                len(full_reply),
                first_token_s or 0.0,
                first_audio_s or 0.0,
                total_s,
                live_stream.total_bytes if live_stream else 0,
            )
            self._last_turn_summary = {
                "turn_id": turn.turn_id,
                "mode": "streaming",
                "transcript": transcript,
                "reply_chars": len(full_reply),
                "segments": sentence_count,
                "stt_s": round(stt_s, 3),
                "first_token_s": round(first_token_s, 3) if first_token_s is not None else None,
                "first_audio_s": round(first_audio_s, 3) if first_audio_s is not None else None,
                "total_s": round(total_s, 3),
                "audio_bytes": live_stream.total_bytes if live_stream else 0,
            }
        except asyncio.CancelledError:
            producer_task.cancel()
            if encoder is not None:
                await encoder.abort()
            raise
        except Exception:
            producer_task.cancel()
            if encoder is not None:
                await encoder.abort()
            raise

    async def _process_turn(self, turn: VoiceTurn, reason: str) -> None:
        t_start = time.monotonic()
        try:
            if reason == "no_speech" or len(turn.pcm) < 3200:
                LOG.info("Turn %s had no speech; returning to idle", turn.turn_id)
                self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_STT_END, {"text": ""})
                self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, {})
                return

            t_stt = time.monotonic()
            transcript = await self.pipeline.transcribe(bytes(turn.pcm))
            stt_s = time.monotonic() - t_stt
            if turn.aborted:
                return
            LOG.info("Turn %s STT (%.2fs): %r", turn.turn_id, stt_s, transcript)
            self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_STT_END, {"text": transcript})

            if not transcript:
                self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, {})
                return

            self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_START, {})

            if self.cfg.enable_streaming_tts:
                await self._run_streaming_reply(turn, transcript, t_start, stt_s)
                return

            # Non-streaming fallback mode
            t_llm = time.monotonic()
            reply = await self.pipeline.chat(transcript)
            llm_s = time.monotonic() - t_llm
            if turn.aborted:
                return
            LOG.info("Turn %s LLM (%.2fs, %d chars): %s", turn.turn_id, llm_s, len(reply), reply[:100])
            self._send_va_event(
                VoiceAssistantEventType.VOICE_ASSISTANT_INTENT_END,
                {"conversation_id": turn.conversation_id},
            )
            if not reply:
                self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, {})
                return

            self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_TTS_START, {"text": reply})
            t_tts = time.monotonic()
            flac_bytes = await self.pipeline.synthesize_flac(reply)
            tts_s = time.monotonic() - t_tts
            if turn.aborted:
                return

            audio_id = self.audio_store.put(flac_bytes)
            audio_url = f"{self.cfg.public_http_base_url}/audio/{audio_id}.flac"
            LOG.info("Turn %s TTS (%.2fs, %d bytes) -> %s", turn.turn_id, tts_s, len(flac_bytes), audio_url)
            self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_TTS_END, {"url": audio_url})
            self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, {})
            self._last_turn_summary = {
                "turn_id": turn.turn_id,
                "mode": "buffered",
                "transcript": transcript,
                "reply_chars": len(reply),
                "stt_s": round(stt_s, 3),
                "llm_s": round(llm_s, 3),
                "tts_s": round(tts_s, 3),
                "total_s": round(time.monotonic() - t_start, 3),
                "audio_bytes": len(flac_bytes),
            }
        except asyncio.CancelledError:
            return
        except Exception as exc:
            LOG.exception("Turn %s failed: %s", turn.turn_id, exc)
            self._send_va_event(
                VoiceAssistantEventType.VOICE_ASSISTANT_ERROR,
                {"code": "gateway_error", "message": str(exc)[:200]},
            )
            self._send_va_event(VoiceAssistantEventType.VOICE_ASSISTANT_RUN_END, {})
        finally:
            if self._active_turn is turn:
                self._active_turn = None

    def _check_control_auth(self, request: web.Request) -> bool:
        if not self.cfg.control_api_token:
            return True
        auth = request.headers.get("Authorization", "")
        return auth == f"Bearer {self.cfg.control_api_token}"

    def build_web_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/health", self.http_health)
        app.router.add_get("/audio/{audio_id}.flac", self.http_get_audio)
        app.router.add_post("/api/announce", self.http_announce)
        app.router.add_post("/api/stop", self.http_stop)
        app.router.add_post("/api/volume", self.http_volume)
        return app

    async def http_health(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "esphome_connected": self.connected,
                "device_name": self.device_name,
                "esphome_host": self.cfg.esphome_host,
                "media_player_key": self.media_player_key,
                "streaming_tts": self.cfg.enable_streaming_tts,
                "active_turn": self._active_turn.turn_id if self._active_turn else None,
                "last_turn": self._last_turn_summary,
            }
        )

    async def http_get_audio(self, request: web.Request) -> web.Response | web.StreamResponse:
        audio_id = request.match_info["audio_id"]
        item = self.audio_store.get(audio_id)
        if item is None:
            return web.Response(status=404, text="Audio not found or expired")
        if isinstance(item, bytes):
            return web.Response(
                body=item,
                content_type="audio/flac",
                headers={"Content-Length": str(len(item)), "Cache-Control": "no-store"},
            )

        # Live chunked FLAC stream
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "audio/flac",
                "Cache-Control": "no-store",
            },
        )
        await resp.prepare(request)
        try:
            async for chunk in item.iter_chunks():
                await resp.write(chunk)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            try:
                await resp.write_eof()
            except Exception:
                pass
        return resp

    async def http_announce(self, request: web.Request) -> web.Response:
        if not self._check_control_auth(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        if not self.connected or self.client is None:
            return web.json_response({"error": "esphome device not connected"}, status=503)
        payload = await request.json()
        text = str(payload.get("text") or "").strip()
        url = str(payload.get("url") or "").strip()
        voice = payload.get("voice")
        use_stream = bool(payload.get("stream", False))
        if not url:
            if not text:
                return web.json_response({"error": "provide 'text' or 'url'"}, status=400)
            if use_stream:
                splitter = SentenceStreamSplitter()
                sentences = splitter.feed(text) + splitter.flush()
                if not sentences:
                    return web.json_response({"error": "empty text"}, status=400)
                live_stream = LiveAudioStream()
                audio_id = self.audio_store.put(live_stream)
                url = f"{self.cfg.public_http_base_url}/audio/{audio_id}.flac"

                async def _pump_announce() -> None:
                    enc: LiveFlacEncoder | None = None
                    try:
                        for idx, seg in enumerate(sentences):
                            rate, width, channels, pcm = await self.pipeline.synthesize_pcm(seg, voice=voice)
                            if not pcm:
                                continue
                            if enc is None:
                                enc = LiveFlacEncoder(live_stream, rate=rate, width=width, channels=channels)
                                await enc.start()
                            await enc.write_pcm(pcm)
                            if self.cfg.stream_sentence_pause_ms > 0:
                                await enc.write_silence_ms(self.cfg.stream_sentence_pause_ms)
                            if idx + 1 < len(sentences) and payload.get("delay_ms"):
                                await asyncio.sleep(float(payload["delay_ms"]) / 1000.0)
                    finally:
                        if enc is not None:
                            if self.cfg.stream_trailing_silence_ms > 0:
                                await enc.write_silence_ms(self.cfg.stream_trailing_silence_ms)
                            await enc.finish()
                        else:
                            await live_stream.finish()

                pump_task = asyncio.create_task(_pump_announce())
                await asyncio.wait_for(live_stream.first_byte_event.wait(), timeout=10.0)
                finished = await self.client.send_voice_assistant_announcement_await_response(
                    media_id=url,
                    timeout=120.0,
                    text=text,
                )
                await pump_task
                return web.json_response(
                    {
                        "ok": True,
                        "streamed": True,
                        "segments": len(sentences),
                        "url": url,
                        "bytes": live_stream.total_bytes,
                        "finished": bool(getattr(finished, "success", True)),
                    }
                )
            flac_bytes = await self.pipeline.synthesize_flac(text, voice=voice)
            audio_id = self.audio_store.put(flac_bytes)
            url = f"{self.cfg.public_http_base_url}/audio/{audio_id}.flac"

        finished = await self.client.send_voice_assistant_announcement_await_response(
            media_id=url,
            timeout=120.0,
            text=text,
        )
        return web.json_response({"ok": True, "url": url, "finished": bool(getattr(finished, "success", True))})

    async def http_stop(self, request: web.Request) -> web.Response:
        if not self._check_control_auth(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        if not self.connected or self.client is None:
            return web.json_response({"error": "esphome device not connected"}, status=503)
        self._cancel_active_turn("http_stop")
        if self.media_player_key is not None:
            self.client.media_player_command(
                self.media_player_key,
                command=MediaPlayerCommand.STOP,
                announcement=True,
            )
        return web.json_response({"ok": True})

    async def http_volume(self, request: web.Request) -> web.Response:
        if not self._check_control_auth(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        if not self.connected or self.client is None or self.media_player_key is None:
            return web.json_response({"error": "esphome device not connected"}, status=503)
        payload = await request.json()
        level = max(0.0, min(1.0, float(payload["volume"])))
        self.client.media_player_command(self.media_player_key, volume=level)
        return web.json_response({"ok": True, "volume": level})


async def run_gateway(cfg: GatewayConfig) -> None:
    if not cfg.esphome_host:
        raise RuntimeError("ESPHOME_HOST must be set")
    if not cfg.public_http_base_url:
        raise RuntimeError("PUBLIC_HTTP_BASE_URL must be set (LAN URL reachable by ESP32-S3-BOX-3)")

    client = APIClient(
        address=cfg.esphome_host,
        port=cfg.esphome_port,
        password=cfg.esphome_password,
        noise_psk=cfg.esphome_noise_psk or None,
    )
    gw = CiciBoxGateway(cfg, client=client)

    app = gw.build_web_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, cfg.http_host, cfg.http_port)
    await site.start()
    LOG.info(
        "HTTP server listening on %s:%d (public_base=%s, streaming=%s)",
        cfg.http_host,
        cfg.http_port,
        cfg.public_http_base_url,
        cfg.enable_streaming_tts,
    )

    reconnect = ReconnectLogic(
        client=client,
        on_connect=gw.on_connect,
        on_disconnect=gw.on_disconnect,
        name=cfg.esphome_host,
    )
    await reconnect.start()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await stop_event.wait()
    LOG.info("Shutting down CiciBoxGateway...")
    await reconnect.stop()
    await client.disconnect()
    await runner.cleanup()


def run_healthcheck(port: int) -> int:
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5.0) as resp:
            return 0 if resp.status == 200 else 1
    except Exception as exc:
        LOG.error("Healthcheck failed: %s", exc)
        return 1


def main() -> None:
    import sys

    cfg = GatewayConfig.from_env()
    if "--healthcheck" in sys.argv[1:]:
        raise SystemExit(run_healthcheck(cfg.http_port))
    asyncio.run(run_gateway(cfg))


if __name__ == "__main__":
    main()
