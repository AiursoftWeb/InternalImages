# HaVoiceBridge

Lightweight Home Assistant WebSocket voice bridge that connects XiaoAi smart speakers (`xiaomi_miot` conversation sensors + `text.*_play_text`) directly to an OpenAI-compatible LightHappier `/v1/chat/completions` endpoint.

## Image

`hub.aiursoft.com/aiursoft/internalimages/ha-voice-bridge:latest`

## Environment Variables

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `HA_URL` | Yes | — | Home Assistant base URL (e.g. `http://192.168.50.135:8123`) |
| `HA_TOKEN` | Yes | — | Home Assistant Long-Lived Access Token |
| `OPENAI_BASE_URL` | Yes | — | LightHappier OpenAI base URL (e.g. `http://lighthappier_app:5000/v1`) |
| `OPENAI_API_KEY` | Yes | — | Static Bearer API key configured in LightHappier |
| `OPENAI_MODEL` | No | `default` | Target Happier `sessionId` or `default` |
| `ROOM_NAME` | No | `客厅` | Single-room display name (used when `ROOMS_JSON` is unset) |
| `CONVERSATION_ENTITY` | No | `sensor.xiaomi_x10a_0e32_conversation` | HA conversation sensor entity ID |
| `PLAY_TEXT_ENTITY` | No | `text.xiaomi_x10a_0e32_play_text` | HA `play_text` entity ID |
| `MEDIA_PLAYER_ENTITY` | No | `media_player.xiaomi_x10a_0e32_play_control` | HA media player entity ID paused to interrupt XiaoAi |
| `ROOMS_JSON` | No | — | Optional JSON array for multi-room bindings |
| `INTERRUPT_SPEAKER` | No | `true` | Pause `media_player_entity` immediately on new utterance |
| `WAKE_PREFIXES` | No | *(empty)* | Optional comma-separated wake prefixes; empty = full takeover |
| `MAX_TTS_CHUNK_CHARS` | No | `180` | Max characters per TTS chunk |
