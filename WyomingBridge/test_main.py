#!/usr/bin/env python3
"""Unit and end-to-end TCP tests for WyomingBridge."""

from __future__ import annotations

import asyncio
import http.server
import json
import socketserver
import threading
import unittest
from typing import Any

import main as wb


class _MockUpstreamState:
    def __init__(self) -> None:
        self.stt_requests: list[dict[str, Any]] = []
        self.tts_requests: list[dict[str, Any]] = []
        self.voices: list[dict[str, Any]] = [
            {"name": "cici", "filename": "cici.wav", "size_kb": 120.5},
            {"name": "reporter", "filename": "reporter.wav", "size_kb": 98.2},
        ]
        self.stt_reply_text = "打开书房的灯"
        self.tts_wav_bytes = wb.pcm_to_wav_bytes(b"\x01\x02" * 5000, rate=24000, width=2, channels=1)


def _start_mock_http_server(state: _MockUpstreamState) -> tuple[socketserver.TCPServer, str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path == "/api/voices":
                body = json.dumps(state.voices).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            auth = self.headers.get("Authorization", "")

            if self.path == "/v1/audio/transcriptions":
                state.stt_requests.append(
                    {
                        "auth": auth,
                        "content_type": self.headers.get("Content-Type", ""),
                        "body": raw,
                    }
                )
                resp = json.dumps({"text": state.stt_reply_text}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return

            if self.path == "/v1/audio/speech":
                parsed = json.loads(raw.decode("utf-8"))
                state.tts_requests.append({"auth": auth, "payload": parsed})
                wav = state.tts_wav_bytes
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav)))
                self.end_headers()
                self.wfile.write(wav)
                return

            self.send_response(404)
            self.end_headers()

    httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, f"http://127.0.0.1:{port}"


class WyomingBridgeHelpersTest(unittest.TestCase):
    def test_normalize_whisper_language(self) -> None:
        self.assertEqual(wb.normalize_whisper_language("zh-CN"), "zh")
        self.assertEqual(wb.normalize_whisper_language("zh_TW"), "zh")
        self.assertEqual(wb.normalize_whisper_language("en-US"), "en")
        self.assertEqual(wb.normalize_whisper_language("yue"), "zh")
        self.assertEqual(wb.normalize_whisper_language("", default="zh"), "zh")
        self.assertIsNone(wb.normalize_whisper_language("auto", default="zh"))

    def test_clean_text_for_tts(self) -> None:
        raw = "**好的**，已关闭书房空调（climate.lumi_mcn02_3cf4_air_conditioner），详见[面板](https://example.com)。\n- 温度 `20°C`"
        cleaned = wb.clean_text_for_tts(raw)
        self.assertNotIn("climate.lumi", cleaned)
        self.assertNotIn("**", cleaned)
        self.assertNotIn("https://", cleaned)
        self.assertIn("已关闭书房空调", cleaned)
        self.assertIn("面板", cleaned)
        self.assertIn("20°C", cleaned)

    def test_wav_roundtrip(self) -> None:
        pcm = b"\x10\x20" * 1600
        wav_data = wb.pcm_to_wav_bytes(pcm, rate=16000, width=2, channels=1)
        rate, width, channels, decoded = wb.wav_bytes_to_pcm(wav_data)
        self.assertEqual((rate, width, channels), (16000, 2, 1))
        self.assertEqual(decoded, pcm)

    def test_normalize_text_for_matcha(self) -> None:
        raw = "你好 Anduin，我是 Cici！PIR 传感器和 Wi-Fi 正常，室温 24°C。"
        norm = wb.normalize_text_for_matcha(raw)
        self.assertIn("安度因", norm)
        self.assertIn("西西", norm)
        self.assertIn("红外", norm)
        self.assertIn("无线网", norm)
        self.assertIn("24摄氏度", norm)

    def test_split_sentences_for_streaming(self) -> None:
        text = "第一句结束了。第二句在这里！第三句呢？最后一句"
        segs = wb.split_sentences_for_streaming(text, max_segment_chars=20)
        self.assertEqual(segs, ["第一句结束了。", "第二句在这里！", "第三句呢？", "最后一句"])


class WyomingBridgeProtocolTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.state = _MockUpstreamState()
        self.httpd, self.upstream_url = _start_mock_http_server(self.state)
        self.cfg = wb.BridgeConfig(
            host="127.0.0.1",
            port=0,
            stt_base_url=self.upstream_url,
            stt_api_token="stt-secret",
            stt_model="whisperx",
            stt_level="large-v3",
            tts_base_url=self.upstream_url,
            tts_api_token="tts-secret",
            tts_default_voice="cici",
            tts_speech_rate=1.2,
        )
        self.bridge = wb.WyomingBridgeServer(self.cfg)
        self.server = await asyncio.start_server(self.bridge.handle_client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self) -> None:
        self.server.close()
        await self.server.wait_closed()
        self.httpd.shutdown()
        self.httpd.server_close()

    async def test_describe_and_ping_and_healthcheck(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            await wb.write_wyoming_event(writer, wb.WyomingEvent(type="describe"))
            info = await wb.read_wyoming_event(reader)
            assert info is not None
            self.assertEqual(info.type, "info")
            self.assertEqual(len(info.data["asr"]), 1)
            self.assertEqual(info.data["asr"][0]["name"], "aiursoft-whisperx")
            self.assertEqual(len(info.data["tts"]), 1)
            voice_names = [v["name"] for v in info.data["tts"][0]["voices"]]
            self.assertEqual(voice_names, ["cici", "reporter"])

            await wb.write_wyoming_event(writer, wb.WyomingEvent(type="ping", data={"text": "hello"}))
            pong = await wb.read_wyoming_event(reader)
            assert pong is not None
            self.assertEqual(pong.type, "pong")
            self.assertEqual(pong.data.get("text"), "hello")
        finally:
            writer.close()
            await writer.wait_closed()

        hc = await wb.run_healthcheck("127.0.0.1", self.port)
        self.assertEqual(hc, 0)

    async def test_stt_transcribe_flow(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            await wb.write_wyoming_event(writer, wb.WyomingEvent(type="transcribe", data={"language": "zh-CN"}))
            fmt = {"rate": 16000, "width": 2, "channels": 1}
            await wb.write_wyoming_event(writer, wb.WyomingEvent(type="audio-start", data=fmt))
            # 0.25s of 16kHz 16-bit mono PCM = 8000 bytes
            pcm = b"\x00\x01" * 4000
            await wb.write_wyoming_event(writer, wb.WyomingEvent(type="audio-chunk", data=fmt, payload=pcm[:4096]))
            await wb.write_wyoming_event(writer, wb.WyomingEvent(type="audio-chunk", data=fmt, payload=pcm[4096:]))
            await wb.write_wyoming_event(writer, wb.WyomingEvent(type="audio-stop"))

            resp = await wb.read_wyoming_event(reader)
            assert resp is not None
            self.assertEqual(resp.type, "transcript")
            self.assertEqual(resp.data["text"], "打开书房的灯")
        finally:
            writer.close()
            await writer.wait_closed()

        self.assertEqual(len(self.state.stt_requests), 1)
        req = self.state.stt_requests[0]
        self.assertEqual(req["auth"], "Bearer stt-secret")
        self.assertIn(b'name="model"\r\n\r\nwhisperx', req["body"])
        self.assertIn(b'name="level"\r\n\r\nlarge-v3', req["body"])
        self.assertIn(b'name="language"\r\n\r\nzh', req["body"])
        self.assertIn(b"RIFF", req["body"])

    async def test_tts_synthesize_flow(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            await wb.write_wyoming_event(
                writer,
                wb.WyomingEvent(
                    type="synthesize",
                    data={"text": "**好的**，已开灯（light.study_main）", "voice": {"name": "cici"}},
                ),
            )
            start = await wb.read_wyoming_event(reader)
            assert start is not None
            self.assertEqual(start.type, "audio-start")
            self.assertEqual(start.data["rate"], 24000)
            self.assertEqual(start.data["width"], 2)
            self.assertEqual(start.data["channels"], 1)

            received = bytearray()
            while True:
                ev = await wb.read_wyoming_event(reader)
                assert ev is not None
                if ev.type == "audio-chunk":
                    assert ev.payload is not None
                    received.extend(ev.payload)
                elif ev.type == "audio-stop":
                    break
                else:
                    self.fail(f"Unexpected event: {ev.type}")

            self.assertEqual(bytes(received), b"\x01\x02" * 5000)
        finally:
            writer.close()
            await writer.wait_closed()

        self.assertEqual(len(self.state.tts_requests), 1)
        req = self.state.tts_requests[0]
        self.assertEqual(req["auth"], "Bearer tts-secret")
        self.assertEqual(req["payload"]["voice"], "cici")
        self.assertEqual(req["payload"]["response_format"], "wav")
        self.assertEqual(req["payload"]["speed"], 1.2)
        self.assertEqual(req["payload"]["input"], "好的，已开灯")

    async def test_short_audio_returns_empty_transcript(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            await wb.write_wyoming_event(writer, wb.WyomingEvent(type="transcribe", data={"language": "zh"}))
            fmt = {"rate": 16000, "width": 2, "channels": 1}
            await wb.write_wyoming_event(writer, wb.WyomingEvent(type="audio-start", data=fmt))
            await wb.write_wyoming_event(writer, wb.WyomingEvent(type="audio-chunk", data=fmt, payload=b"\x00\x00" * 10))
            await wb.write_wyoming_event(writer, wb.WyomingEvent(type="audio-stop"))

            resp = await wb.read_wyoming_event(reader)
            assert resp is not None
            self.assertEqual(resp.type, "transcript")
            self.assertEqual(resp.data["text"], "")
        finally:
            writer.close()
            await writer.wait_closed()

        self.assertEqual(len(self.state.stt_requests), 0)


class _FakeLocalMatchaTts:
    def __init__(self) -> None:
        self.available = True
        self.voice_name = "matcha-zh-en"
        self.sample_rate = 16000
        self.calls: list[str] = []

    def synthesize_segment_pcm_sync(self, text: str) -> bytes:
        self.calls.append(text)
        return b"\x05\x06" * 800


class WyomingBridgeLocalMatchaTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.state = _MockUpstreamState()
        self.httpd, self.upstream_url = _start_mock_http_server(self.state)
        self.fake_local = _FakeLocalMatchaTts()
        self.cfg = wb.BridgeConfig(
            host="127.0.0.1",
            port=0,
            stt_base_url=self.upstream_url,
            tts_base_url=self.upstream_url,
            tts_default_voice="cici",
            local_tts_voice_name="matcha-zh-en",
        )
        self.bridge = wb.WyomingBridgeServer(self.cfg, local_tts=self.fake_local)  # type: ignore[arg-type]
        self.server = await asyncio.start_server(self.bridge.handle_client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self) -> None:
        self.server.close()
        await self.server.wait_closed()
        self.httpd.shutdown()
        self.httpd.server_close()

    async def test_describe_lists_local_matcha_and_upstream_voices(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            await wb.write_wyoming_event(writer, wb.WyomingEvent(type="describe"))
            info = await wb.read_wyoming_event(reader)
            assert info is not None
            voice_names = [v["name"] for v in info.data["tts"][0]["voices"]]
            self.assertEqual(voice_names, ["matcha-zh-en", "cici", "reporter"])
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_local_matcha_streams_sentences_without_calling_upstream(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            await wb.write_wyoming_event(
                writer,
                wb.WyomingEvent(
                    type="synthesize",
                    data={"text": "书房窗帘已拉上。室温24°C。", "voice": {"name": "matcha-zh-en"}},
                ),
            )
            start = await wb.read_wyoming_event(reader)
            assert start is not None
            self.assertEqual(start.type, "audio-start")
            self.assertEqual(start.data["rate"], 16000)

            received = bytearray()
            while True:
                ev = await wb.read_wyoming_event(reader)
                assert ev is not None
                if ev.type == "audio-chunk":
                    assert ev.payload is not None
                    received.extend(ev.payload)
                elif ev.type == "audio-stop":
                    break
                else:
                    self.fail(f"Unexpected event: {ev.type}")
            self.assertEqual(bytes(received), b"\x05\x06" * 1600)
        finally:
            writer.close()
            await writer.wait_closed()

        self.assertEqual(self.fake_local.calls, ["书房窗帘已拉上。", "室温24°C。"])
        self.assertEqual(len(self.state.tts_requests), 0)


class WyomingBridgeEdgeCircuitBreakerTest(unittest.IsolatedAsyncioTestCase):
    async def test_normalize_camel_case_and_acronyms_for_matcha(self) -> None:
        raw = "ProArt上的Docker和GitHub PR已经通过OTA更新，SSH和API正常。"
        norm = wb.normalize_text_for_matcha(raw)
        self.assertIn("Pro Art", norm)
        self.assertIn("Git Hub", norm)
        self.assertIn("P R", norm)
        self.assertIn("O T A", norm)
        self.assertIn("S S H", norm)
        self.assertIn("A P I", norm)

    async def test_edge_tts_success_then_failure_blacklists_for_4h_then_recovers(self) -> None:
        now = [1000.0]
        edge_calls: list[str] = []
        should_fail = [False]

        async def fake_edge_fetcher(text: str) -> bytes:
            edge_calls.append(text)
            if should_fail[0]:
                raise TimeoutError("simulated Microsoft Edge-TTS timeout")
            return b"\x11\x22" * 1200  # 2400 bytes at 24kHz

        fake_local = _FakeLocalMatchaTts()
        cfg = wb.BridgeConfig(
            edge_tts_enabled=True,
            edge_tts_voice_name="edge-xiaoyi",
            edge_tts_ms_voice="zh-CN-XiaoyiNeural",
            edge_tts_cooldown_seconds=14400.0,  # 4 hours
            local_tts_voice_name="matcha-zh-en",
        )
        edge = wb.EdgeTtsWithCircuitBreaker(
            cfg,
            fallback_local_tts=fake_local,  # type: ignore[arg-type]
            clock=lambda: now[0],
            edge_pcm_fetcher=fake_edge_fetcher,
        )
        self.assertTrue(edge.available)
        self.assertFalse(edge.is_blocked())

        # 1. Healthy Edge-TTS call
        pcm1, eng1 = await edge.synthesize_segment_pcm("ProArt 一切正常。")
        self.assertEqual(eng1, "edge-tts")
        self.assertEqual(pcm1, b"\x11\x22" * 1200)
        self.assertEqual(len(edge_calls), 1)
        self.assertEqual(len(fake_local.calls), 0)

        # 2. Edge-TTS fails/times out -> trips 4h circuit breaker AND seamlessly falls back to Matcha on SAME sentence!
        should_fail[0] = True
        pcm2, eng2 = await edge.synthesize_segment_pcm("第二句触发熔断。")
        self.assertEqual(eng2, "matcha-fallback")
        self.assertTrue(edge.is_blocked())
        self.assertAlmostEqual(edge.remaining_cooldown_seconds(), 14400.0, places=1)
        self.assertEqual(edge.trip_count, 1)
        self.assertEqual(len(edge_calls), 2)
        self.assertEqual(fake_local.calls, ["第二句触发熔断。"])
        # Matcha 16kHz (800 samples = 1600 bytes) resampled to 24kHz (~1200 samples = 2400 bytes)
        self.assertGreater(len(pcm2), 2000)

        # 3. 2 hours later (still within 4h blacklist): MUST NOT call Edge-TTS at all, straight to Matcha!
        now[0] += 7200.0
        should_fail[0] = False  # Even if Microsoft came back, we honor the 4h blacklist!
        pcm3, eng3 = await edge.synthesize_segment_pcm("两小时内继续走本地。")
        self.assertEqual(eng3, "matcha-fallback")
        self.assertEqual(len(edge_calls), 2)  # zero network calls during 4h cooldown
        self.assertEqual(len(fake_local.calls), 2)
        self.assertGreater(len(pcm3), 2000)

        # 4. 4 hours + 1 second after trip: cooldown expires -> automatically probes Edge-TTS and recovers!
        now[0] += 7201.0
        self.assertFalse(edge.is_blocked())
        pcm4, eng4 = await edge.synthesize_segment_pcm("四小时后恢复微软晓伊。")
        self.assertEqual(eng4, "edge-tts")
        self.assertEqual(pcm4, b"\x11\x22" * 1200)
        self.assertEqual(len(edge_calls), 3)
        self.assertFalse(edge.is_blocked())

    async def test_edge_tts_slow_hang_trips_total_timeout_and_falls_back(self) -> None:
        now = [500.0]

        async def slow_fetcher(text: str) -> bytes:
            await asyncio.sleep(5.0)
            return b"\x00\x00" * 100

        fake_local = _FakeLocalMatchaTts()
        cfg = wb.BridgeConfig(
            edge_tts_enabled=True,
            edge_tts_total_timeout_seconds=0.1,
            edge_tts_cooldown_seconds=14400.0,
        )
        edge = wb.EdgeTtsWithCircuitBreaker(
            cfg,
            fallback_local_tts=fake_local,  # type: ignore[arg-type]
            clock=lambda: now[0],
            edge_pcm_fetcher=slow_fetcher,
        )
        pcm, eng = await edge.synthesize_segment_pcm("超时测试。")
        self.assertEqual(eng, "matcha-fallback")
        self.assertTrue(edge.is_blocked())
        self.assertEqual(edge.trip_count, 1)
        self.assertGreater(len(pcm), 2000)

    async def test_wyoming_protocol_edge_voice_describe_and_stream(self) -> None:
        async def fake_edge_fetcher(text: str) -> bytes:
            return b"\x33\x44" * 600

        fake_local = _FakeLocalMatchaTts()
        cfg = wb.BridgeConfig(
            host="127.0.0.1",
            port=0,
            edge_tts_enabled=True,
            edge_tts_voice_name="edge-xiaoyi",
            local_tts_voice_name="matcha-zh-en",
        )
        edge = wb.EdgeTtsWithCircuitBreaker(
            cfg,
            fallback_local_tts=fake_local,  # type: ignore[arg-type]
            edge_pcm_fetcher=fake_edge_fetcher,
        )
        bridge = wb.WyomingBridgeServer(cfg, local_tts=fake_local, edge_tts=edge)  # type: ignore[arg-type]
        server = await asyncio.start_server(bridge.handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                await wb.write_wyoming_event(writer, wb.WyomingEvent(type="describe"))
                info = await wb.read_wyoming_event(reader)
                assert info is not None
                voices = [v["name"] for v in info.data["tts"][0]["voices"]]
                self.assertEqual(voices, ["edge-xiaoyi", "matcha-zh-en"])

                await wb.write_wyoming_event(
                    writer,
                    wb.WyomingEvent(
                        type="synthesize",
                        data={"text": "ProArt 正常。Docker 正常。", "voice": {"name": "edge-xiaoyi"}},
                    ),
                )
                start = await wb.read_wyoming_event(reader)
                assert start is not None
                self.assertEqual(start.type, "audio-start")
                self.assertEqual(start.data["rate"], 24000)

                received = bytearray()
                while True:
                    ev = await wb.read_wyoming_event(reader)
                    assert ev is not None
                    if ev.type == "audio-chunk":
                        assert ev.payload is not None
                        received.extend(ev.payload)
                    elif ev.type == "audio-stop":
                        break
                self.assertEqual(bytes(received), b"\x33\x44" * 1200)
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            server.close()
            await server.wait_closed()


if __name__ == "__main__":
    unittest.main()
