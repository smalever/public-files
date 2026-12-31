import asyncio
import base64
import importlib.util
import os
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock, skipUnless

spec = importlib.util.spec_from_file_location('multimodal_public', Path(__file__).with_name('__init__.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

def telegram_event(uid='123', chat='123', kind='private'):
    return SimpleNamespace(source=SimpleNamespace(platform='telegram', chat_type=kind, user_id=uid, chat_id=chat), text='', media_urls=[], media_types=[])


class AuthorizationTests(TestCase):

    def test_gateway_missing_fails_closed(self):
        with mock.patch.dict(os.environ, {'TELEGRAM_HOME_CHANNEL': '123'}):
            self.assertFalse(m._is_owner_dm_telegram_event(telegram_event(), None))

    def test_only_authorized_owner_dm_is_processed(self):
        with mock.patch.dict(os.environ, {'TELEGRAM_HOME_CHANNEL': '123'}):
            yes = SimpleNamespace(_is_user_authorized_for_source=lambda source: True)
            no = SimpleNamespace(_is_user_authorized_for_source=lambda source: False)
            self.assertTrue(m._is_owner_dm_telegram_event(telegram_event(), yes))
            for event, gateway in [(telegram_event('456', '456'), yes), (telegram_event(kind='group'), yes), (telegram_event(), no), (telegram_event(), object())]:
                self.assertFalse(m._is_owner_dm_telegram_event(event, gateway))

    def test_sticker_adapter_patches_are_not_installed(self):
        class Context:
            llm = None
            def register_auxiliary_task(self, *a, **k): pass
            def register_hook(self, *a, **k): pass
        with mock.patch.object(m, '_patch_adapter_when_ready') as patch:
            m.register(Context())
            patch.assert_not_called()

    def test_unauthorized_hook_does_not_call_analyzer(self):
        event = telegram_event()
        event.media_urls = ['fake.mp3']
        event.media_types = ['audio/mpeg']
        analyzer = mock.AsyncMock()
        with mock.patch.dict(os.environ, {'TELEGRAM_HOME_CHANNEL': '123'}):
            result = asyncio.run(m.pre_gateway_dispatch_handler(event=event, gateway=None, analyzer=analyzer))
        self.assertIsNone(result)
        analyzer.assert_not_awaited()


class MediaReadTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).parent)))
        self.gateway = SimpleNamespace(_is_user_authorized_for_source=lambda source: True)
        self.enterContext(mock.patch.dict(os.environ, {'TELEGRAM_HOME_CHANNEL': '123', 'HERMES_HOME': str(self.root)}))
        self.complete = mock.AsyncMock(return_value=SimpleNamespace(text='Unexpected provider call'))
        self.enterContext(mock.patch.object(m, '_CTX', SimpleNamespace(llm=SimpleNamespace(acomplete=self.complete))))

    def dispatch(self, *attachments):
        event = telegram_event()
        event.text = 'Synthetic caption'
        event.media_urls = [str(path) for path, _ in attachments]
        event.media_types = [mime for _, mime in attachments]
        result = asyncio.run(m.pre_gateway_dispatch_handler(
            event=event, gateway=self.gateway, cache_root=self.root, pdf_cache_root=self.root,
        ))
        self.assertEqual(result['action'], 'rewrite')
        self.assertEqual(event.media_urls, [])
        self.assertEqual(event.media_types, [])
        self.assertEqual(event.message_type, 'text')
        return result['text']

    def test_authorized_image_and_pdf_use_one_confined_open_each(self):
        image_data = b'\x89PNG\r\n\x1a\nSynthetic image bytes'
        pdf_data = b'%PDF-1.7\nSynthetic document bytes'
        nested = self.root / 'album'
        nested.mkdir()
        image = nested / 'photo.png'
        pdf = self.root / 'document.pdf'
        image.write_bytes(image_data)
        pdf.write_bytes(pdf_data)
        complete = mock.AsyncMock(side_effect=[
            SimpleNamespace(text='Image description'),
            SimpleNamespace(text=f'Document text\n{m._PDF_END}'),
        ])
        with mock.patch.object(m, '_CTX', SimpleNamespace(llm=SimpleNamespace(acomplete=complete))), \
                mock.patch.object(m.os, 'open', wraps=os.open) as open_fd:
            text = self.dispatch((image, 'image/png'), (pdf, 'application/pdf'))
        self.assertIn('Image description', text)
        self.assertIn('Document text', text)
        self.assertIn('Synthetic caption', text)
        self.assertEqual(complete.await_count, 2)
        parts = [c.kwargs['messages'][0]['content'][1] for c in complete.await_args_list]
        self.assertEqual(parts[0]['image_url']['url'], 'data:image/png;base64,' + base64.b64encode(image_data).decode())
        self.assertEqual(parts[1]['file'], {
            'filename': pdf.name, 'file_data': 'data:application/pdf;base64,' + base64.b64encode(pdf_data).decode(),
        })
        for path in (image, pdf):
            opens = [c for c in open_fd.call_args_list if c.args[0] == path.name]
            self.assertEqual(len(opens), 1)
            self.assertIsInstance(opens[0].kwargs['dir_fd'], int)
            self.assertTrue(opens[0].args[1] & os.O_NOFOLLOW)

    @skipUnless(shutil.which('ffmpeg'), 'ffmpeg is not installed')
    def test_authorized_audio_sends_native_and_converted_mp3(self):
        wav = self.root / 'silence.wav'
        mp3 = self.root / 'silence.mp3'
        m4a = self.root / 'silence.m4a'
        with wave.open(str(wav), 'wb') as handle:
            handle.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            handle.writeframes(b'\0' * 3200)
        subprocess.run([
            'ffmpeg', '-nostdin', '-v', 'error', '-i', str(wav), '-c:a', 'libmp3lame', str(mp3),
        ], check=True)
        subprocess.run([
            'ffmpeg', '-nostdin', '-v', 'error', '-i', str(wav), '-c:a', 'aac', str(m4a),
        ], check=True)
        complete = mock.AsyncMock(return_value=SimpleNamespace(text='Audio description'))
        with mock.patch.object(m, '_CTX', SimpleNamespace(llm=SimpleNamespace(acomplete=complete))), \
                mock.patch.object(m.os, 'open', wraps=os.open) as open_fd:
            text = self.dispatch((mp3, 'audio/mpeg'), (wav, 'audio/wav'), (m4a, 'audio/mp4'))
        self.assertIn('Audio description', text)
        self.assertEqual(complete.await_count, 3)
        for path, call in zip((mp3, wav, m4a), complete.await_args_list):
            part = call.kwargs['messages'][0]['content'][1]
            self.assertEqual(part['type'], 'input_audio')
            self.assertEqual(part['input_audio']['format'], 'mp3')
            data = base64.b64decode(part['input_audio']['data'], validate=True)
            if path == mp3:
                self.assertEqual(data, mp3.read_bytes())
            else:
                self.assertTrue(data.startswith(b'ID3'))
            self.assertEqual(sum(c.args[0] == path.name for c in open_fd.call_args_list), 1)

    def test_rejected_paths_never_reach_provider(self):
        cache = self.root / 'images'
        cache.mkdir()
        outside = self.root / 'outside.png'
        outside.write_bytes(b'\x89PNG\r\n\x1a\n')
        local = cache / 'photo.png'
        local.write_bytes(outside.read_bytes())
        leaf_link = cache / 'linked.png'
        leaf_link.symlink_to(local)
        parent_link = cache / 'linked-dir'
        parent_link.symlink_to(cache, target_is_directory=True)
        linked_root = self.root / 'linked-cache'
        linked_root.symlink_to(cache, target_is_directory=True)
        empty = cache / 'empty.png'
        empty.touch()
        invalid = cache / 'invalid.png'
        invalid.write_bytes(b'not an image')
        directory = cache / 'directory.png'
        directory.mkdir()
        fifo = cache / 'fifo.png'
        os.mkfifo(fifo)
        for path, root in [
            (outside, cache), (leaf_link, cache), (parent_link / local.name, cache),
            (linked_root / local.name, linked_root), (cache / '..' / outside.name, cache),
            (empty, cache), (invalid, cache), (directory, cache), (fifo, cache),
            (cache / 'missing.png', cache),
        ]:
            with self.subTest(path=path), self.assertRaises(m.ImagePolicyError):
                m._load_image(path, cache_root=root)
        with self.assertLogs(m.logger, 'WARNING'):
            text = self.dispatch((leaf_link, 'image/png'))
        self.assertIn('Изображение не обработано', text)
        self.complete.assert_not_awaited()

    def test_file_limits_and_batch_rejection_before_provider(self):
        for ext, mime, cap, header, rejected in [
            ('png', 'image/png', 'MAX_IMAGE_BYTES', b'\x89PNG\r\n\x1a\n', 'Изображение не обработано'),
            ('mp3', 'audio/mpeg', 'MAX_AUDIO_BYTES', b'ID3', 'Звуковой файл не обработан'),
            ('pdf', 'application/pdf', 'MAX_PDF_BYTES', b'%PDF-', 'PDF 1 не распознан'),
        ]:
            first = self.root / f'first.{ext}'
            second = self.root / f'second.{ext}'
            small = header.ljust(12, b'0')
            first.write_bytes(small)
            second.write_bytes(small)
            with self.subTest(ext=ext), self.assertLogs(m.logger, 'WARNING'):
                with mock.patch.object(m, cap, 11):
                    self.assertIn(rejected, self.dispatch((first, mime)))
                if ext != 'pdf':
                    with mock.patch.object(m, cap, 23):
                        self.assertIn('Суммарный размер', self.dispatch((first, mime), (second, mime)))
            self.complete.assert_not_awaited()

    def test_pdf_remains_direct_child_and_signature_checked(self):
        nested = self.root / 'nested'
        nested.mkdir()
        valid_but_nested = nested / 'document.pdf'
        valid_but_nested.write_bytes(b'%PDF-synthetic')
        invalid = self.root / 'invalid.pdf'
        invalid.write_bytes(b'not a PDF')
        with self.assertLogs(m.logger, 'WARNING'):
            text = self.dispatch((valid_but_nested, 'application/pdf'), (invalid, 'application/pdf'))
        for index in (1, 2):
            self.assertIn(f'PDF {index} не распознан', text)
        self.complete.assert_not_awaited()

    def test_read_limit_does_not_rely_on_reported_size(self):
        file = self.root / 'synthetic.bin'
        file.write_bytes(b'abcd')
        snapshot = SimpleNamespace(st_mode=file.stat().st_mode, st_size=1)
        with mock.patch.object(m.os, 'fstat', return_value=snapshot), \
                mock.patch.object(m.os, 'read', wraps=os.read) as read:
            with self.assertRaises(ValueError):
                m._read_cached_media(file, self.root, 2, ValueError)
        self.assertEqual([c.args[1] for c in read.call_args_list], [3])
        self.assertEqual(m._read_cached_media(file, self.root, 4, ValueError)[1], b'abcd')

    def test_fallback_task_invoked_after_three_primary_failures(self):
        pdf = self.root / 'retry.pdf'
        pdf.write_bytes(b'%PDF-synthetic')
        seen_tasks = []

        async def complete(**kwargs):
            seen_tasks.append(kwargs.get('task'))
            if len(seen_tasks) <= 3:
                raise RuntimeError('primary down')
            return SimpleNamespace(text='Страница 1: ок\n<<<END_OF_PDF>>>')

        self.complete.side_effect = complete
        with self.assertLogs(m.logger, 'WARNING'):
            text = self.dispatch((pdf, 'application/pdf'))
        self.assertIn('Страница 1: ок', text)
        self.assertEqual(seen_tasks, [
            'telegram_multimodal',
            'telegram_multimodal',
            'telegram_multimodal',
            'telegram_multimodal_fallback',
        ])
