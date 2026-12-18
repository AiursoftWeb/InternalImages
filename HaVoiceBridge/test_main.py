from datetime import datetime, timezone
import json
import unittest
from typing import Any

import main


class HaVoiceBridgeTests(unittest.TestCase):
    def _base_env(self) -> dict[str, str]:
        return {
            "HA_URL": "http://192.168.50.135:8123",
            "HA_TOKEN": "ha-token",
            "OPENAI_BASE_URL": "http://lighthappier_app:5000/v1",
            "OPENAI_API_KEY": "lh-key",
            "OPENAI_MODEL": "default",
            "ROOM_NAME": "客厅",
            "CONVERSATION_ENTITY": "sensor.xiaomi_x10a_0e32_conversation",
            "PLAY_TEXT_ENTITY": "text.xiaomi_x10a_0e32_play_text",
            "MEDIA_PLAYER_ENTITY": "media_player.xiaomi_x10a_0e32_play_control",
        }

    def test_load_config_single_and_multi_room(self) -> None:
        cfg = main.load_config(self._base_env())
        self.assertEqual(len(cfg.rooms), 1)
        self.assertEqual(cfg.rooms[0].name, "客厅")

        env = self._base_env()
        env["ROOMS_JSON"] = json.dumps(
            [
                {
                    "name": "客厅",
                    "conversation_entity": "sensor.lr_conv",
                    "play_text_entity": "text.lr_play",
                    "media_player_entity": "media_player.lr",
                },
                {
                    "name": "书房",
                    "conversation_entity": "sensor.study_conv",
                    "play_text_entity": "text.study_play",
                    "model": "sess-study",
                },
            ]
        )
        cfg2 = main.load_config(env)
        self.assertEqual(len(cfg2.rooms), 2)
        self.assertEqual(cfg2.rooms[1].model, "sess-study")

    def test_wake_prefix_filtering(self) -> None:
        self.assertEqual(main.match_wake_prefix("拉上窗帘", []), "拉上窗帘")
        self.assertIsNone(main.match_wake_prefix("unavailable", []))
        self.assertEqual(main.match_wake_prefix("问西西，明天天气怎么样", ["问西西"]), "明天天气怎么样")
        self.assertIsNone(main.match_wake_prefix("打开客厅灯", ["问西西"]))

    def test_clean_and_split_tts(self) -> None:
        raw = "好的！已向主卧空调（climate.lumi_mcn02_3cf4_air_conditioner）下发指令。\n- **书房窗帘**已关闭。\n查看 [详情](https://example.com) 和 `code`。\n```python\nprint(1)\n```"
        cleaned = main.clean_for_tts(raw)
        self.assertNotIn("**", cleaned)
        self.assertNotIn("https://", cleaned)
        self.assertNotIn("print(1)", cleaned)
        self.assertNotIn("climate.lumi_mcn02_3cf4_air_conditioner", cleaned)
        self.assertIn("已向主卧空调下发指令", cleaned)
        self.assertIn("书房窗帘已关闭", cleaned)

        long_text = "第一句话很长。" * 25
        chunks = main.split_tts_chunks(long_text, max_chars=40)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c), 40)

    def test_live_steer_when_busy_resolves_default_session(self) -> None:
        calls: list[tuple[str, Any]] = []

        def fake_http(url: str, headers: dict[str, str], payload: Any, timeout: int) -> Any:
            calls.append((url, payload))
            if url.endswith("/v1/models"):
                return {
                    "object": "list",
                    "data": [
                        {"id": "default", "title": "Default session (sess-living-room)"}
                    ],
                }
            return {"ok": True}

        cfg = main.load_config(self._base_env())
        fixed_now = datetime(2026, 12, 18, 13, 1, 5, tzinfo=timezone.utc)
        bridge = main.HaVoiceBridge(cfg, http_fn=fake_http, now_fn=lambda: fixed_now)
        bridge.busy_rooms.add("sensor.xiaomi_x10a_0e32_conversation")

        state = {
            "state": "不用管空调了，说说怎么做烤红薯",
            "attributes": {
                "content": "不用管空调了，说说怎么做烤红薯",
                "timestamp": "2026-12-18T13:01:00.000000+00:00",
            },
        }
        handled = bridge.handle_state_object_sync("sensor.xiaomi_x10a_0e32_conversation", state)
        self.assertTrue(handled)
        self.assertEqual(calls[0][0], "http://192.168.50.135:8123/api/services/media_player/media_pause")
        self.assertEqual(calls[1][0], "http://lighthappier_app:5000/v1/models")
        self.assertEqual(calls[2][0], "http://lighthappier_app:5000/v1/sessions/sess-living-room/messages")
        self.assertEqual(calls[2][1]["text"], "[客厅语音] 不用管空调了，说说怎么做烤红薯")

    def test_end_to_end_interrupt_ask_and_speak_with_dedup(self) -> None:
        calls: list[tuple[str, Any]] = []

        def fake_http(url: str, headers: dict[str, str], payload: Any, timeout: int) -> Any:
            calls.append((url, payload))
            if url.endswith("/chat/completions"):
                return {
                    "choices": [
                        {"message": {"role": "assistant", "content": "好的，已经帮你拉上书房窗帘。"}}
                    ]
                }
            return {}

        cfg = main.load_config(self._base_env())
        now_box = [datetime(2026, 12, 18, 12, 3, 8, tzinfo=timezone.utc)]
        bridge = main.HaVoiceBridge(cfg, http_fn=fake_http, now_fn=lambda: now_box[0])

        state = {
            "state": "把书房窗帘拉上",
            "attributes": {
                "content": "把书房窗帘拉上",
                "timestamp": "2026-12-18T12:03:06.758000+00:00",
            },
        }
        handled = bridge.handle_state_object_sync("sensor.xiaomi_x10a_0e32_conversation", state)
        self.assertTrue(handled)
        self.assertEqual(len(calls), 3)
        self.assertTrue(calls[0][0].endswith("/api/services/media_player/media_pause"))
        self.assertTrue(calls[1][0].endswith("/v1/chat/completions"))
        self.assertEqual(calls[1][1]["messages"][0]["content"], "[客厅语音] 把书房窗帘拉上")
        self.assertTrue(calls[2][0].endswith("/api/services/text/set_value"))
        self.assertEqual(calls[2][1]["value"], "好的，已经帮你拉上书房窗帘。")

        # Same timestamp must be deduplicated
        handled_dup = bridge.handle_state_object_sync("sensor.xiaomi_x10a_0e32_conversation", state)
        self.assertFalse(handled_dup)
        self.assertEqual(len(calls), 3)

        # Reload event missing attributes.timestamp (only last_updated) must be ignored
        reload_without_ts = {
            "state": "把书房窗帘拉上",
            "last_updated": "2026-12-18T15:23:53.859098+00:00",
            "attributes": {"content": "把书房窗帘拉上"},
        }
        self.assertFalse(bridge.handle_state_object_sync("sensor.xiaomi_x10a_0e32_conversation", reload_without_ts))
        self.assertEqual(len(calls), 3)

        # Stale utterance (> 60s old) must be ignored even if never seen before
        now_box[0] = datetime(2026, 12, 18, 15, 24, 0, tzinfo=timezone.utc)
        stale_state = {
            "state": "你想吃烤红薯吗",
            "attributes": {
                "content": "你想吃烤红薯吗",
                "timestamp": "2026-12-18T13:41:23.203000+00:00",
            },
        }
        self.assertFalse(bridge.handle_state_object_sync("sensor.xiaomi_x10a_0e32_conversation", stale_state))
        self.assertEqual(len(calls), 3)

        # Same utterance with a fresh newer timestamp must trigger again
        now_box[0] = datetime(2026, 12, 18, 15, 25, 2, tzinfo=timezone.utc)
        state2 = {
            "state": "把书房窗帘拉上",
            "attributes": {
                "content": "把书房窗帘拉上",
                "timestamp": "2026-12-18T15:25:00.000000+00:00",
            },
        }
        handled_repeat = bridge.handle_state_object_sync("sensor.xiaomi_x10a_0e32_conversation", state2)
        self.assertTrue(handled_repeat)
        self.assertEqual(len(calls), 6)


if __name__ == "__main__":
    unittest.main()
