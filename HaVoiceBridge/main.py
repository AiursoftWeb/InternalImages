#!/usr/bin/env python3
"""Home Assistant XiaoAi voice bridge to OpenAI-compatible LightHappier API."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timezone
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("ha-voice-bridge")

HEALTH_FILE = Path(os.environ.get("HEALTH_FILE", "/tmp/ha-voice-bridge-healthy"))


@dataclass(frozen=True)
class RoomBinding:
    name: str
    conversation_entity: str
    play_text_entity: str
    media_player_entity: str = ""
    model: str = ""


@dataclass(frozen=True)
class BridgeConfig:
    ha_url: str
    ha_token: str
    openai_base_url: str
    openai_api_key: str
    openai_model: str
    openai_timeout_seconds: int
    rooms: list[RoomBinding]
    interrupt_speaker: bool
    wake_prefixes: list[str]
    max_tts_chunk_chars: int
    prompt_template: str
    ignore_regex: str = ""
    max_utterance_age_seconds: int = 60


def parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def load_config(env: dict[str, str] | None = None) -> BridgeConfig:
    e = env if env is not None else dict(os.environ)

    ha_url = e.get("HA_URL", "").strip().rstrip("/")
    ha_token = e.get("HA_TOKEN", "").strip()
    openai_base_url = e.get("OPENAI_BASE_URL", "").strip().rstrip("/")
    openai_api_key = e.get("OPENAI_API_KEY", "").strip()
    openai_model = e.get("OPENAI_MODEL", "default").strip() or "default"
    openai_timeout_seconds = max(10, int(e.get("OPENAI_TIMEOUT_SECONDS", "120") or "120"))
    interrupt_speaker = parse_bool(e.get("INTERRUPT_SPEAKER"), True)
    wake_prefixes = [p.strip() for p in e.get("WAKE_PREFIXES", "").split(",") if p.strip()]
    max_tts_chunk_chars = max(40, int(e.get("MAX_TTS_CHUNK_CHARS", "180") or "180"))
    prompt_template = e.get("PROMPT_TEMPLATE", "[{room}语音] {text}").strip() or "[{room}语音] {text}"
    ignore_regex = e.get("IGNORE_REGEX", "").strip()
    max_utterance_age_seconds = max(5, int(e.get("MAX_UTTERANCE_AGE_SECONDS", "60") or "60"))

    rooms: list[RoomBinding] = []
    rooms_json = e.get("ROOMS_JSON", "").strip()
    if rooms_json:
        parsed = json.loads(rooms_json)
        if not isinstance(parsed, list):
            raise ValueError("ROOMS_JSON must be a JSON array.")
        for item in parsed:
            rooms.append(
                RoomBinding(
                    name=str(item.get("name", "客厅")).strip() or "客厅",
                    conversation_entity=str(item["conversation_entity"]).strip(),
                    play_text_entity=str(item["play_text_entity"]).strip(),
                    media_player_entity=str(item.get("media_player_entity", "")).strip(),
                    model=str(item.get("model", "")).strip(),
                )
            )
    else:
        conv = e.get("CONVERSATION_ENTITY", "sensor.xiaomi_x10a_0e32_conversation").strip()
        play = e.get("PLAY_TEXT_ENTITY", "text.xiaomi_x10a_0e32_play_text").strip()
        media = e.get("MEDIA_PLAYER_ENTITY", "media_player.xiaomi_x10a_0e32_play_control").strip()
        name = e.get("ROOM_NAME", "客厅").strip() or "客厅"
        if conv and play:
            rooms.append(
                RoomBinding(
                    name=name,
                    conversation_entity=conv,
                    play_text_entity=play,
                    media_player_entity=media,
                )
            )

    if not ha_url or not ha_token:
        raise ValueError("HA_URL and HA_TOKEN are required.")
    if not openai_base_url or not openai_api_key:
        raise ValueError("OPENAI_BASE_URL and OPENAI_API_KEY are required.")
    if not rooms:
        raise ValueError("At least one room binding must be configured.")

    return BridgeConfig(
        ha_url=ha_url,
        ha_token=ha_token,
        openai_base_url=openai_base_url,
        openai_api_key=openai_api_key,
        openai_model=openai_model,
        openai_timeout_seconds=openai_timeout_seconds,
        rooms=rooms,
        interrupt_speaker=interrupt_speaker,
        wake_prefixes=wake_prefixes,
        max_tts_chunk_chars=max_tts_chunk_chars,
        prompt_template=prompt_template,
        ignore_regex=ignore_regex,
        max_utterance_age_seconds=max_utterance_age_seconds,
    )


def match_wake_prefix(text: str, wake_prefixes: list[str]) -> str | None:
    """Return cleaned utterance if allowed, or None if filtered out by wake_prefixes."""
    clean = text.strip()
    if not clean or clean.lower() in ("unknown", "unavailable"):
        return None
    if not wake_prefixes:
        return clean
    for prefix in wake_prefixes:
        if clean.startswith(prefix):
            rest = clean[len(prefix) :].lstrip(" ，,：:。！!")
            return rest if rest else None
    return None


def clean_for_tts(text: str) -> str:
    """Strip Markdown noise so XiaoAi reads replies naturally."""
    # Remove fenced code blocks completely
    s = re.sub(r"```[\s\S]*?```", " ", text)
    # Remove parenthesized Home Assistant entity IDs like （climate.lumi_mcn02_3cf4_air_conditioner）
    s = re.sub(r"[（(]\s*[a-z_]+\.[a-z0-9_]+\s*[）)]", "", s)
    # Remove bare Home Assistant entity IDs
    s = re.sub(r"\b(?:climate|light|switch|sensor|binary_sensor|button|cover|fan|humidifier|vacuum|media_player|text|water_heater|weather)\.[a-z0-9_]+\b", "", s)
    # Replace markdown links [label](url) -> label
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    # Remove inline code backticks and bold/italic markers
    s = re.sub(r"[`*_~#>|]+", "", s)
    # Remove raw URLs
    s = re.sub(r"https?://\S+", "", s)
    # Remove leading markdown list dashes
    s = re.sub(r"(?m)^\s*[-•]\s+", "", s)
    # Collapse whitespace/newlines into natural pauses
    s = re.sub(r"\n+", "。", s)
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"。{2,}", "。", s)
    return s.lstrip(" 。").strip()


def split_tts_chunks(text: str, max_chars: int = 180) -> list[str]:
    clean = clean_for_tts(text)
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]

    sentences = re.split(r"(?<=[。！？!?；;])", clean)
    chunks: list[str] = []
    buf = ""
    for sent in sentences:
        sent = sent.strip()
        if not sent:
            continue
        if len(buf) + len(sent) <= max_chars:
            buf += sent
        else:
            if buf:
                chunks.append(buf)
                buf = ""
            while len(sent) > max_chars:
                chunks.append(sent[:max_chars])
                sent = sent[max_chars:]
            buf = sent
    if buf:
        chunks.append(buf)
    return chunks


def parse_iso_utc(raw_ts: str) -> datetime | None:
    if not raw_ts:
        return None
    try:
        dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def extract_utterance(state_obj: dict[str, Any] | None) -> tuple[str, str]:
    """Extract (utterance_text, speech_timestamp) strictly from attributes.timestamp."""
    if not state_obj:
        return "", ""
    attrs = state_obj.get("attributes") or {}
    content = str(attrs.get("content") or state_obj.get("state") or "").strip()
    # Never fall back to HA's last_updated/last_changed: xiaomi_miot reloads update
    # last_updated without new speech and would replay hours-old utterances.
    ts = str(attrs.get("timestamp") or "").strip()
    return content, ts


def http_json_request(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None = None,
    timeout: int = 30,
) -> dict[str, Any] | list[Any] | None:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method="POST" if payload is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8").strip()
        return json.loads(raw) if raw else None


class HaVoiceBridge:
    def __init__(self, config: BridgeConfig, http_fn=http_json_request, now_fn=None) -> None:
        self.config = config
        self.http_fn = http_fn
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.rooms_by_entity = {r.conversation_entity: r for r in config.rooms}
        self.last_seen_dt: dict[str, datetime] = {}
        self.busy_rooms: set[str] = set()
        self.queued_utterances: dict[str, deque[str]] = {}
        self._resolved_default_session_id: str | None = None
        self._ignore_pattern = re.compile(config.ignore_regex) if config.ignore_regex else None

    @property
    def ha_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.config.ha_token}",
            "Content-Type": "application/json",
        }

    @property
    def openai_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.config.openai_api_key}",
            "Content-Type": "application/json",
        }

    def seed_initial_timestamps(self) -> None:
        for entity_id in self.rooms_by_entity:
            try:
                st = self.http_fn(f"{self.config.ha_url}/api/states/{entity_id}", self.ha_headers, None, 15)
                if isinstance(st, dict):
                    _, ts = extract_utterance(st)
                    dt = parse_iso_utc(ts)
                    if dt is not None:
                        self.last_seen_dt[entity_id] = dt
                        logger.info("Seeded %s at timestamp=%s", entity_id, ts)
            except Exception as ex:
                logger.warning("Failed to seed initial state for %s: %s", entity_id, ex)

    def call_ha_service(self, domain: str, service: str, data: dict[str, Any]) -> None:
        url = f"{self.config.ha_url}/api/services/{domain}/{service}"
        self.http_fn(url, self.ha_headers, data, 15)

    def speak(self, room: RoomBinding, text: str) -> None:
        chunks = split_tts_chunks(text, self.config.max_tts_chunk_chars)
        for idx, chunk in enumerate(chunks):
            logger.info("[%s] TTS (%d/%d): %s", room.name, idx + 1, len(chunks), chunk)
            self.call_ha_service(
                "text",
                "set_value",
                {"entity_id": room.play_text_entity, "value": chunk},
            )
            if idx + 1 < len(chunks):
                # Approximate speaking duration (~4.5 chars/sec) so chunks don't cut each other off.
                time.sleep(max(1.5, min(12.0, len(chunk) / 4.5)))

    def resolve_session_id_for_steer(self, room: RoomBinding) -> str | None:
        model = (room.model or self.config.openai_model).strip()
        if model and model.lower() != "default" and not model.lower().startswith(("gpt-", "claude-", "gemini-")):
            return model
        if self._resolved_default_session_id:
            return self._resolved_default_session_id
        try:
            resp = self.http_fn(f"{self.config.openai_base_url}/models", self.openai_headers, None, 10)
            if isinstance(resp, dict):
                for item in resp.get("data") or []:
                    if item.get("id") == "default":
                        title = str(item.get("title") or "")
                        m = re.search(r"\(([A-Za-z0-9_\-]+)\)", title)
                        if m:
                            self._resolved_default_session_id = m.group(1)
                            return self._resolved_default_session_id
        except Exception as ex:
            logger.debug("Failed to resolve default session ID from /v1/models: %s", ex)
        return None

    def steer_lighthappier(self, room: RoomBinding, utterance: str) -> bool:
        session_id = self.resolve_session_id_for_steer(room)
        if not session_id:
            return False
        prompt = self.config.prompt_template.format(room=room.name, text=utterance)
        url = f"{self.config.openai_base_url}/sessions/{session_id}/messages"
        self.http_fn(url, self.openai_headers, {"text": prompt}, 15)
        logger.info("[%s] Steered active session %s with: %s", room.name, session_id, utterance)
        return True

    def ask_lighthappier(self, room: RoomBinding, utterance: str) -> str:
        prompt = self.config.prompt_template.format(room=room.name, text=utterance)
        model = room.model or self.config.openai_model
        url = f"{self.config.openai_base_url}/chat/completions"
        resp = self.http_fn(
            url,
            self.openai_headers,
            {
                "model": model,
                "stream": False,
                "messages": [{"role": "user", "content": prompt}],
            },
            self.config.openai_timeout_seconds + 15,
        )
        if not isinstance(resp, dict):
            raise RuntimeError("Unexpected non-JSON response from OpenAI endpoint.")
        choices = resp.get("choices") or []
        if not choices:
            raise RuntimeError("No choices returned from OpenAI endpoint.")
        return str((choices[0].get("message") or {}).get("content") or "").strip()

    def handle_state_object_sync(self, entity_id: str, new_state: dict[str, Any] | None) -> bool:
        room = self.rooms_by_entity.get(entity_id)
        if room is None:
            return False

        raw_text, ts = extract_utterance(new_state)
        speech_dt = parse_iso_utc(ts)
        if speech_dt is None:
            return False

        prev_dt = self.last_seen_dt.get(entity_id)
        if prev_dt is not None and speech_dt <= prev_dt:
            return False

        age_seconds = (self.now_fn() - speech_dt).total_seconds()
        if age_seconds > self.config.max_utterance_age_seconds:
            logger.info(
                "[%s] Ignoring stale utterance (age=%.0fs > %ds, ts=%s): %s",
                room.name,
                age_seconds,
                self.config.max_utterance_age_seconds,
                ts,
                raw_text,
            )
            self.last_seen_dt[entity_id] = speech_dt
            return False

        self.last_seen_dt[entity_id] = speech_dt

        utterance = match_wake_prefix(raw_text, self.config.wake_prefixes)
        if not utterance:
            return False

        if self._ignore_pattern and self._ignore_pattern.search(utterance):
            logger.info("[%s] Ignored utterance by IGNORE_REGEX: %s", room.name, utterance)
            return False

        if entity_id in self.busy_rooms:
            if self.config.interrupt_speaker and room.media_player_entity:
                try:
                    self.call_ha_service("media_player", "media_pause", {"entity_id": room.media_player_entity})
                except Exception as ex:
                    logger.debug("[%s] Interrupt media_pause failed during steer: %s", room.name, ex)
            try:
                if self.steer_lighthappier(room, utterance):
                    return True
            except Exception as ex:
                logger.warning("[%s] Live steer failed, falling back to queue: %s", room.name, ex)

            q = self.queued_utterances.setdefault(entity_id, deque(maxlen=3))
            q.append(utterance)
            logger.info("[%s] Queued utterance while busy (depth=%d): %s", room.name, len(q), utterance)
            return True

        self.busy_rooms.add(entity_id)
        try:
            current: str | None = utterance
            while current is not None:
                logger.info("[%s] Heard: %s (ts=%s)", room.name, current, ts)
                if self.config.interrupt_speaker and room.media_player_entity:
                    try:
                        self.call_ha_service("media_player", "media_pause", {"entity_id": room.media_player_entity})
                    except Exception as ex:
                        logger.debug("[%s] Interrupt media_pause failed: %s", room.name, ex)

                reply = self.ask_lighthappier(room, current)
                if reply:
                    self.speak(room, reply)
                else:
                    logger.warning("[%s] Empty reply received for utterance: %s", room.name, current)

                q = self.queued_utterances.get(entity_id)
                current = q.popleft() if q else None
            return True
        except Exception as ex:
            logger.error("[%s] Bridge error: %s", room.name, ex)
            try:
                self.speak(room, "抱歉，刚才连接西西失败了，请稍后再试。")
            except Exception as tts_ex:
                logger.warning("[%s] Failed to speak error notice: %s", room.name, tts_ex)
            return False
        finally:
            self.busy_rooms.discard(entity_id)

    async def run_forever(self) -> None:
        import websockets  # Installed via python3-websockets in container

        ws_url = re.sub(r"^http", "ws", self.config.ha_url, count=1) + "/api/websocket"
        await asyncio.to_thread(self.seed_initial_timestamps)

        backoff = 1
        while True:
            try:
                logger.info("Connecting to Home Assistant WebSocket: %s", ws_url)
                async with websockets.connect(ws_url, ping_interval=30, ping_timeout=15) as ws:
                    auth_req = json.loads(await ws.recv())
                    if auth_req.get("type") != "auth_required":
                        raise RuntimeError(f"Unexpected HA WS greeting: {auth_req}")

                    await ws.send(json.dumps({"type": "auth", "access_token": self.config.ha_token}))
                    auth_resp = json.loads(await ws.recv())
                    if auth_resp.get("type") != "auth_ok":
                        raise RuntimeError(f"HA WS auth failed: {auth_resp}")

                    await ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
                    sub_resp = json.loads(await ws.recv())
                    if not sub_resp.get("success"):
                        raise RuntimeError(f"HA WS subscribe failed: {sub_resp}")

                    logger.info(
                        "Connected and watching %d room(s): %s",
                        len(self.config.rooms),
                        ", ".join(f"{r.name}({r.conversation_entity})" for r in self.config.rooms),
                    )
                    backoff = 1
                    touch_health()

                    while True:
                        try:
                            raw_msg = await asyncio.wait_for(ws.recv(), timeout=45)
                        except asyncio.TimeoutError:
                            touch_health()
                            continue

                        touch_health()
                        msg = json.loads(raw_msg)
                        if msg.get("type") != "event":
                            continue
                        data = (msg.get("event") or {}).get("data") or {}
                        entity_id = data.get("entity_id", "")
                        if entity_id in self.rooms_by_entity:
                            new_state = data.get("new_state")
                            asyncio.create_task(asyncio.to_thread(self.handle_state_object_sync, entity_id, new_state))
            except Exception as ex:
                logger.warning("WebSocket loop error: %s. Reconnecting in %ds...", ex, backoff)
                await asyncio.sleep(backoff)
                backoff = min(30, backoff * 2)


def touch_health() -> None:
    try:
        HEALTH_FILE.write_text(str(int(time.time())), encoding="utf-8")
    except OSError:
        pass


def check_health() -> int:
    try:
        ts = int(HEALTH_FILE.read_text(encoding="utf-8").strip())
        age = time.time() - ts
        if age <= 120:
            return 0
        print(f"Health file stale ({age:.0f}s old)", file=sys.stderr)
        return 1
    except Exception as ex:
        print(f"Health check failed: {ex}", file=sys.stderr)
        return 1


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--healthcheck":
        return check_health()

    config = load_config()
    bridge = HaVoiceBridge(config)
    asyncio.run(bridge.run_forever())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
