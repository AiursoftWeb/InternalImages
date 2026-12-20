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
import signal
import sys
import time
import urllib.error
import urllib.request
import uuid
import wave
from typing import Any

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
        )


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
    def __init__(self, cfg: BridgeConfig, clients: UpstreamClients | None = None) -> None:
        self.cfg = cfg
        self.clients = clients or UpstreamClients(cfg)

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
        if self.cfg.tts_base_url:
            voice_names = await asyncio.to_thread(self.clients.list_tts_voices_sync)
            tts_voices = [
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
                for vname in voice_names
            ]
            tts_programs.append(
                {
                    "name": "aiursoft-reportertts",
                    "description": "Aiursoft ReporterTTS (IndexTTS)",
                    "attribution": {
                        "name": "Aiursoft",
                        "url": self.cfg.tts_attribution_url,
                    },
                    "installed": True,
                    "version": "1.0.0",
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
                    if not spoken_text or not self.cfg.tts_base_url:
                        await write_wyoming_event(
                            writer, WyomingEvent(type="audio-start", data={"rate": 22050, "width": 2, "channels": 1})
                        )
                        await write_wyoming_event(writer, WyomingEvent(type="audio-stop", data={}))
                        continue

                    t0 = time.monotonic()
                    try:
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
    if not cfg.stt_base_url and not cfg.tts_base_url:
        raise RuntimeError("At least one of STT_BASE_URL or TTS_BASE_URL must be configured")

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
        "WyomingBridge listening on %s:%d (STT=%s, TTS=%s)",
        cfg.host,
        cfg.port,
        cfg.stt_base_url or "disabled",
        cfg.tts_base_url or "disabled",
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
