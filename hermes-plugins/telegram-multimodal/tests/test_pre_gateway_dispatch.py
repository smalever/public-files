import asyncio
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

PLUGIN = Path(__file__).parents[1] / "__init__.py"
spec = importlib.util.spec_from_file_location("tma_dispatch_test", PLUGIN)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

OWNER = "123"
OGG = b"OggS" + b"\x00" * 64


class PreGatewayDispatchTests(unittest.TestCase):
    def setUp(self):
        self.cache_root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.audio = self.cache_root / "sample.ogg"
        self.audio.write_bytes(OGG)
        self.enterContext(patch.dict(os.environ, {"TELEGRAM_HOME_CHANNEL": OWNER}))
        self.authorize = Mock(return_value=True)
        self.gateway = SimpleNamespace(_is_user_authorized_for_source=self.authorize)

    def event(self, **source_fields):
        source = dict(platform="telegram", chat_type="dm", chat_id=OWNER, user_id=OWNER)
        source.update(source_fields)
        return SimpleNamespace(
            source=SimpleNamespace(**source), media_urls=[str(self.audio)],
            media_types=["audio/ogg"], media_text_inlined=[False],
            message_type="voice", text="послушай",
        )

    def dispatch(self, event, analyzer, **kwargs):
        kwargs.setdefault("gateway", self.gateway)
        return asyncio.run(module.pre_gateway_dispatch_handler(
            event=event, analyzer=analyzer, cache_root=self.cache_root, **kwargs,
        ))

    def test_processes_telegram_owner_dm_audio_snapshot(self):
        event = self.event()
        analyzer = AsyncMock(return_value="Текст: Привет!")
        result = self.dispatch(event, analyzer)
        self.authorize.assert_called_once_with(event.source)
        analyzer.assert_awaited_once_with(OGG, "ogg", mime_type="audio/ogg")
        self.assertEqual(result["action"], "rewrite")
        self.assertIn("Текст: Привет!", result["text"])
        self.assertIn("послушай", result["text"])
        self.assertEqual((event.media_urls, event.media_types, event.media_text_inlined), ([], [], []))
        self.assertEqual(event.message_type, "text")

    def test_handles_analyzer_failure_gracefully(self):
        event = self.event()
        analyzer = AsyncMock(side_effect=RuntimeError("Upstream timeout"))
        result = self.dispatch(event, analyzer)
        analyzer.assert_awaited_once_with(OGG, "ogg", mime_type="audio/ogg")
        self.assertEqual(result["action"], "rewrite")
        self.assertIn("Не удалось расшифровать аудио: Upstream timeout", result["text"])
        self.assertEqual(event.media_urls, [])

    def assert_untouched(self, event):
        self.assertEqual(event.text, "послушай")
        self.assertEqual(event.media_urls, [str(self.audio)])
        self.assertEqual(event.media_types, ["audio/ogg"])
        self.assertEqual(event.media_text_inlined, [False])
        self.assertEqual(event.message_type, "voice")

    def test_wrong_source_dimensions_are_rejected_before_gateway_check(self):
        analyzer = AsyncMock()
        for fields in ({"platform": "discord"}, {"chat_type": "group"},
                       {"chat_id": "456"}, {"user_id": "456"}, {"user_id": None}):
            with self.subTest(fields=fields):
                event = self.event(**fields)
                self.assertIsNone(self.dispatch(event, analyzer))
                self.assert_untouched(event)
        self.authorize.assert_not_called()
        analyzer.assert_not_awaited()

    def test_gateway_denial_precedes_media_classification(self):
        self.authorize.return_value = False
        event = self.event()
        analyzer = AsyncMock()
        with patch.object(module, "_classify_event_media", wraps=module._classify_event_media) as classify:
            self.assertIsNone(self.dispatch(event, analyzer))
            classify.assert_not_called()
        self.authorize.assert_called_once_with(event.source)
        analyzer.assert_not_awaited()
        self.assert_untouched(event)

    def test_missing_incompatible_or_raising_gateway_does_not_process(self):
        def broken(_):
            raise RuntimeError("test authorization error")

        analyzer = AsyncMock()
        for gateway in (None, object(), SimpleNamespace(_is_user_authorized_for_source=broken)):
            with self.subTest(gateway=gateway):
                event = self.event()
                self.assertIsNone(self.dispatch(event, analyzer, gateway=gateway))
                self.assert_untouched(event)
        analyzer.assert_not_awaited()

    def test_authorization_requires_boolean_success(self):
        analyzer = AsyncMock()
        for decision in (None, "indeterminate", 1):
            with self.subTest(decision=decision):
                self.authorize.return_value = decision
                event = self.event()
                self.assertIsNone(self.dispatch(event, analyzer))
                self.assert_untouched(event)
        analyzer.assert_not_awaited()

    def test_async_authorizer_is_incompatible(self):
        authorize = AsyncMock(return_value=True)
        analyzer = AsyncMock()
        event = self.event()
        gateway = SimpleNamespace(_is_user_authorized_for_source=authorize)
        self.assertIsNone(self.dispatch(event, analyzer, gateway=gateway))
        authorize.assert_not_awaited()
        analyzer.assert_not_awaited()
        self.assert_untouched(event)

    def test_loads_bounded_audio_bytes_with_detected_format(self):
        with patch.object(module, "MAX_AUDIO_BYTES", len(OGG)):
            loaded = module._load_audio(self.audio, cache_root=self.cache_root)
        self.assertEqual(loaded, (self.audio, OGG, "ogg", "audio/ogg"))

    def test_rejects_path_outside_cache(self):
        allowed = self.cache_root / "allowed"
        allowed.mkdir()
        with self.assertRaises(module.AudioPolicyError):
            module._load_audio(self.audio, cache_root=allowed)

    def test_rejects_symlink(self):
        link = self.cache_root / "link.ogg"
        link.symlink_to(self.audio)
        with self.assertRaises(module.AudioPolicyError):
            module._load_audio(link, cache_root=self.cache_root)

    def test_rejects_oversized_audio(self):
        with patch.object(module, "MAX_AUDIO_BYTES", len(OGG) - 1):
            with self.assertRaises(module.AudioPolicyError):
                module._load_audio(self.audio, cache_root=self.cache_root)

    def test_rejects_unsupported_header(self):
        self.audio.write_bytes(b"not an audio signature")
        with self.assertRaises(module.AudioPolicyError):
            module._load_audio(self.audio, cache_root=self.cache_root)

    def test_audio_batch_over_budget_reaches_no_analyzer(self):
        other = self.cache_root / "other.ogg"
        other.write_bytes(OGG)
        event = self.event()
        event.media_urls.append(str(other))
        event.media_types.append("audio/ogg")
        analyzer = AsyncMock()
        with patch.object(module, "MAX_AUDIO_BYTES", len(OGG) * 2 - 1):
            result = self.dispatch(event, analyzer)
        analyzer.assert_not_awaited()
        self.assertIn("Суммарный размер", result["text"])
        self.assertEqual(event.media_urls, [])


if __name__ == "__main__":
    unittest.main()
