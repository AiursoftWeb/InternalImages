#!/usr/bin/env python3
"""Unit and end-to-end streaming tests for CiciBoxGateway."""

from __future__ import annotations

import asyncio
import math
import struct
import unittest
from typing import Any, AsyncIterator

from aiohttp.test_utils import TestClient, TestServer
from aioesphomeapi import MediaPlayerCommand, VoiceAssistantAudioSettings, VoiceAssistantEventType

import gateway as gw


def _make_silence(ms: int) -> bytes:
    samples = 16000 * ms // 1000
    return b"\x00\x00" * samples


def _make_speech_like(ms: int) -> bytes:
    samples = 16000 * ms // 1000
    out = bytearray()
    for i in range(samples):
        t = i / 16000.0
        val = (
            0.45 * math.sin(2 * math.pi * 220 * t)
            + 0.30 * math.sin(2 * math.pi * 440 * t)
            + 0.20 * math.sin(2 * math.pi * 880 * t)
        )
        out.extend(struct.pack("<h", int(val * 24000)))
    return bytes(out)


class _FakeAPIClient:
    def __init__(self) -> None:
        self.events: list[tuple[VoiceAssistantEventType, dict[str, str]]] = []
        self.media_commands: list[dict[str, Any]] = []
        self.announcements: list[dict[str, Any]] = []
        self.tts_end_event = asyncio.Event()

    def send_voice_assistant_event(self, event_type: VoiceAssistantEventType, data: dict[str, str] | None) -> None:
        self.events.append((event_type, dict(data or {})))
        if event_type == VoiceAssistantEventType.VOICE_ASSISTANT_TTS_END:
            self.tts_end_event.set()

    def media_player_command(
        self,
        key: int,
        *,
        command: MediaPlayerCommand | None = None,
        volume: float | None = None,
        media_url: str | None = None,
        announcement: bool | None = None,
    ) -> None:
        self.media_commands.append(
            {"key": key, "command": command, "volume": volume, "media_url": media_url, "announcement": announcement}
        )

    async def send_voice_assistant_announcement_await_response(
        self, media_id: str, timeout: float, text: str = "", preannounce_media_id: str = "", start_conversation: bool = False
    ) -> Any:
        self.announcements.append({"media_id": media_id, "text": text})

        class _Res:
            success = True

        return _Res()


class _FakePipeline:
    def __init__(
        self,
        transcript: str = "拉上书房的窗帘",
        reply: str = "好的，已经帮你拉上书房的窗帘了。",
        deltas: list[str] | None = None,
        delta_delay: float = 0.0,
    ) -> None:
        self.transcript = transcript
        self.reply = reply
        self.deltas = deltas or ["第一句已经好了。", "第二句紧接着跟上！", "最后收尾"]
        self.delta_delay = delta_delay
        self.stt_calls: list[bytes] = []
        self.llm_calls: list[str] = []
        self.tts_calls: list[tuple[str, str | None]] = []

    async def transcribe(self, pcm: bytes) -> str:
        self.stt_calls.append(pcm)
        return self.transcript

    async def chat(self, user_text: str) -> str:
        self.llm_calls.append(user_text)
        return self.reply

    async def chat_stream(self, user_text: str) -> AsyncIterator[str]:
        self.llm_calls.append(user_text)
        for d in self.deltas:
            if self.delta_delay > 0:
                await asyncio.sleep(self.delta_delay)
            yield d

    async def synthesize_pcm(self, text: str, voice: str | None = None) -> tuple[int, int, int, bytes]:
        self.tts_calls.append((text, voice))
        return 16000, 2, 1, _make_speech_like(500)

    async def synthesize_flac(self, text: str, voice: str | None = None) -> bytes:
        self.tts_calls.append((text, voice))
        return b"fLaC\x00\x00\x00\x22" + b"\x00" * 64


class CiciBoxGatewayTest(unittest.IsolatedAsyncioTestCase):
    async def test_sentence_splitter_streams_cleanly_and_skips_code_blocks(self) -> None:
        sp = gw.SentenceStreamSplitter(soft_break_chars=40)
        self.assertEqual(sp.feed("你好，"), [])
        self.assertEqual(sp.feed("我是西西。接下来"), ["你好，我是西西。"])
        self.assertEqual(sp.feed("看代码```python\nprint(1)\n```明白了吗？"), ["接下来看代码", "明白了吗？"])
        self.assertEqual(sp.feed("尾巴"), [])
        self.assertEqual(sp.flush(), ["尾巴"])

    async def test_vad_detects_speech_then_silence_end(self) -> None:
        det = gw.SpeechEndpointDetector(aggressiveness=2, min_speech_ms=150, silence_timeout_ms=300)
        self.assertIsNone(det.feed(_make_silence(120)))
        self.assertIsNone(det.feed(_make_speech_like(300)))
        self.assertTrue(det.speech_detected)
        self.assertEqual(det.feed(_make_silence(600)), "speech_end")

    async def test_vad_detects_no_speech_timeout(self) -> None:
        det = gw.SpeechEndpointDetector(aggressiveness=2, min_speech_ms=150, silence_timeout_ms=300, no_speech_timeout_ms=600)
        self.assertEqual(det.feed(_make_silence(660)), "no_speech")

    async def test_streaming_turn_starts_audio_before_llm_finishes(self) -> None:
        cfg = gw.GatewayConfig(
            esphome_host="127.0.0.1",
            public_http_base_url="http://127.0.0.1:10401",
            enable_streaming_tts=True,
            stream_sentence_pause_ms=60,
            stream_trailing_silence_ms=700,
            vad_min_speech_ms=150,
            vad_silence_timeout_ms=300,
        )
        fake_api = _FakeAPIClient()
        # 3 sentences spaced 0.25s apart -> TTS_END must fire right after sentence 1, BEFORE sentence 3 arrives!
        fake_pipe = _FakePipeline(
            deltas=["第一句先开口说话。", "第二句还在慢慢生成。", "第三句最后才到。"],
            delta_delay=0.25,
        )
        gateway = gw.CiciBoxGateway(cfg, pipeline=fake_pipe, client=fake_api)  # type: ignore[arg-type]
        gateway.connected = True
        gateway.device_name = "cici-box-3-test"
        gateway.media_player_key = 42

        await gateway.handle_start("conv-stream", 0, VoiceAssistantAudioSettings(), "Hi Cici")
        await gateway.handle_audio(_make_speech_like(300))
        await gateway.handle_audio(_make_silence(600))

        # TTS_END should arrive BEFORE all 3 sentences have finished!
        await asyncio.wait_for(fake_api.tts_end_event.wait(), timeout=3.0)
        self.assertLess(len(fake_pipe.tts_calls), 3)

        tts_end_url = [d["url"] for ev, d in fake_api.events if ev == VoiceAssistantEventType.VOICE_ASSISTANT_TTS_END][0]
        audio_path = tts_end_url.replace("http://127.0.0.1:10401", "")

        async with TestClient(TestServer(gateway.build_web_app())) as client:
            r = await client.get(audio_path)
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Content-Type"), "audio/flac")
            body = await r.read()
            self.assertTrue(body.startswith(b"fLaC"))
            self.assertGreater(len(body), 500)

        for _ in range(50):
            if gateway._active_turn is None:
                break
            await asyncio.sleep(0.02)
        self.assertIsNone(gateway._active_turn)
        self.assertEqual(len(fake_pipe.tts_calls), 3)

    async def test_trailing_silence_pads_final_flac_duration(self) -> None:
        pcm = _make_speech_like(500)
        flac_short = await gw.pcm_to_flac_48k_bytes(pcm, rate=16000, width=2, channels=1)
        flac_padded = await gw.pcm_to_flac_48k_bytes(pcm + _make_silence(700), rate=16000, width=2, channels=1)
        self.assertTrue(flac_short.startswith(b"fLaC"))
        self.assertTrue(flac_padded.startswith(b"fLaC"))
        self.assertGreater(len(flac_padded), len(flac_short))

        async def _decode_48k_pcm_len(flac_bytes: bytes) -> int:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "flac", "-i", "pipe:0", "-f", "s16le", "pipe:1",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            )
            out, _ = await proc.communicate(flac_bytes)
            self.assertEqual(proc.returncode, 0)
            return len(out)

        len_short = await _decode_48k_pcm_len(flac_short)
        len_padded = await _decode_48k_pcm_len(flac_padded)
        # 700ms at 48kHz 16-bit mono = 67,200 bytes (allow small resampler filter tolerance)
        self.assertAlmostEqual(len_padded - len_short, 67200, delta=64)

    async def test_buffered_mode_and_http_control_endpoints(self) -> None:
        cfg = gw.GatewayConfig(
            esphome_host="127.0.0.1",
            public_http_base_url="http://127.0.0.1:10401",
            enable_streaming_tts=False,
            vad_min_speech_ms=150,
            vad_silence_timeout_ms=300,
        )
        fake_api = _FakeAPIClient()
        fake_pipe = _FakePipeline()
        gateway = gw.CiciBoxGateway(cfg, pipeline=fake_pipe, client=fake_api)  # type: ignore[arg-type]
        gateway.connected = True
        gateway.device_name = "cici-box-3-test"
        gateway.media_player_key = 42

        await gateway.handle_start("conv-1", 0, VoiceAssistantAudioSettings(), "Hi Cici")
        await gateway.handle_audio(_make_speech_like(300))
        await gateway.handle_audio(_make_silence(600))
        for _ in range(50):
            if gateway._active_turn is None:
                break
            await asyncio.sleep(0.02)
        self.assertIsNone(gateway._active_turn)

        async with TestClient(TestServer(gateway.build_web_app())) as client:
            rh = await client.get("/health")
            self.assertEqual(rh.status, 200)
            jh = await rh.json()
            self.assertTrue(jh["esphome_connected"])

            rs = await client.post("/api/stop")
            self.assertEqual(rs.status, 200)
            self.assertEqual(fake_api.media_commands[-1]["command"], MediaPlayerCommand.STOP)

            rv = await client.post("/api/volume", json={"volume": 0.9})
            self.assertEqual(rv.status, 200)
            self.assertEqual(fake_api.media_commands[-1]["volume"], 0.9)

            ra = await client.post("/api/announce", json={"text": "测试播报"})
            self.assertEqual(ra.status, 200)
            self.assertEqual(len(fake_api.announcements), 1)


if __name__ == "__main__":
    unittest.main()
