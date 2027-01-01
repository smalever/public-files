import importlib.util
import sys
import base64
import io
import tempfile
from pathlib import Path
from unittest import TestCase, mock
from PIL import Image

spec = importlib.util.spec_from_file_location('image_safety_engine', Path(__file__).with_name('engine.py'))
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)

class SafetyTests(TestCase):
    def test_missing_file_safety_rejects_local_reference(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / 'image.png'
            Image.new('RGB', (2, 2)).save(path)
            with mock.patch.dict(sys.modules, {'agent.file_safety': None}):
                with self.assertRaises(ValueError):
                    m.load_reference_image(str(path))

    def test_bad_endpoint_never_contacts_provider(self):
        client = mock.Mock()
        for url in ['http://example.test/v1', 'https://user:pass@example.test/v1', 'https://example.test/v1?x=y', 'https:///v1', 'https://example.test:bad/v1']:
            result = m.generate_image_request(prompt='test', base_url=url, api_key='secret', client=client)
            self.assertFalse(result['success'], url)
            self.assertIsNone(m.fetch_available_models(url, 'secret', client=client))
        client.post.assert_not_called()
        client.get.assert_not_called()

    def test_generation_uses_inline_data_without_fetching_returned_urls(self):
        buf = io.BytesIO()
        Image.new('RGB', (2, 2)).save(buf, format='PNG')
        client = mock.Mock()
        client.post.return_value.status_code = 200
        client.post.return_value.headers = {}
        client.post.return_value.json.return_value = {'data': [{'b64_json': base64.b64encode(buf.getvalue()).decode()}]}
        with tempfile.TemporaryDirectory() as home:
            result = m.generate_image_request(prompt='test', base_url='https://example.test/v1', api_key='secret', client=client, hermes_home=Path(home))
            self.assertTrue(result['success'])
            self.assertTrue(Path(result['image']).is_file())
        client.get.assert_not_called()
        self.assertEqual(client.post.call_args.args[0], 'https://example.test/v1/images/generations')

    def test_model_list_uses_api_prefix(self):
        client = mock.Mock()
        client.get.return_value.status_code = 200
        client.get.return_value.json.return_value = {'data': [{'id': 'test-model'}]}
        self.assertEqual(m.fetch_available_models('https://example.test/v1', 'secret', client=client), {'test-model'})
        self.assertEqual(client.get.call_args.args[0], 'https://example.test/v1/models')

    def test_internal_http_allowed_public_http_rejected(self):
        self.assertTrue(m._valid_endpoint("https://example.test/v1"))
        self.assertTrue(m._valid_endpoint("http://100.64.0.10:3000/v1"))
        self.assertTrue(m._valid_endpoint("http://127.0.0.1:3000/v1"))
        with mock.patch.object(m.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 0))]):
            self.assertFalse(m._valid_endpoint("http://public.example.test/v1"))
        with mock.patch.object(m.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("100.64.0.10", 0))]):
            self.assertTrue(m._valid_endpoint("http://internal.example.test:3000/v1"))

    def test_nano_banana_3_aliases_and_legacy_fallback_to_auto(self):
        for alias in ("nano", "nb3", "nano-banana-3", "gemini-nano-banana-3"):
            self.assertEqual(m.resolve_model_id(alias), "gemini-nano-banana-3", alias)
        for legacy in ("nb2", "nano-banana-2", "nanobanana2", "gemini-3.1-flash-image"):
            self.assertIsNone(m.resolve_model_id(legacy), legacy)
        self.assertTrue(m.MODELS["gemini-nano-banana-3"].supports_transparent)
        with tempfile.TemporaryDirectory() as home:
            state_path = m.state_file_path(Path(home))
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text('{"mode": "pinned", "pinned_model": "gemini-3.1-flash-image"}', encoding='utf-8')
            pref = m.load_preference(Path(home))
            self.assertEqual(pref["mode"], "auto")
            self.assertIsNone(pref["pinned_model"])

    def test_gemini_transparent_injects_prompt_and_preserves_rgba_png(self):
        buf = io.BytesIO()
        Image.new('RGBA', (4, 4), (0, 255, 0, 0)).save(buf, format='PNG')
        b64_png = base64.b64encode(buf.getvalue()).decode()
        client = mock.Mock()
        client.post.return_value.status_code = 200
        client.post.return_value.headers = {}
        client.post.return_value.json.return_value = {
            'choices': [{'message': {'content': None, 'images': [{'image_url': {'url': f'data:image/png;base64,{b64_png}'}}]}}]
        }
        with tempfile.TemporaryDirectory() as home:
            result = m.generate_image_request(
                prompt='green oak leaf sticker',
                model='gemini-nano-banana-3',
                background='transparent',
                base_url='https://example.test/v1',
                api_key='secret',
                client=client,
                hermes_home=Path(home),
            )
            self.assertTrue(result['success'])
            self.assertEqual(result['model'], 'gemini-nano-banana-3')
            self.assertEqual(result['format'], 'PNG')
            self.assertTrue(result['has_alpha'])
            self.assertFalse(any('не поддерживает прозрачн' in w for w in result.get('warnings', [])))
        sent_payload = client.post.call_args.kwargs['json']
        sent_prompt = sent_payload['messages'][0]['content']
        self.assertIn('RGBA PNG', sent_prompt)
        self.assertEqual(client.post.call_args.args[0], 'https://example.test/v1/chat/completions')
