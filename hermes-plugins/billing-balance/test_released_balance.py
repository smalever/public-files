import importlib.util
import os
import unittest
from pathlib import Path
from unittest.mock import patch
from decimal import Decimal

spec = importlib.util.spec_from_file_location('balance', Path(__file__).with_name('__init__.py'))
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


def fetch(items):
    responses = [{'data': [{'id': x['model_name']} for x in items]}, {'data': items}]
    with patch.object(b, '_config', return_value=('test-pat', 'https://example.test')), patch.object(b, '_get_json', side_effect=responses):
        return b.fetch_dynamic_prices('https://example.test', 'test-key')


class SecurityTest(unittest.TestCase):
    def test_origins(self):
        with patch.object(b.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 0))]):
            for url in ['', 'http://example.test', 'https://user:secret@example.test',
                        'https://example.test/api', 'https://example.test?',
                        'https://example.test#', 'https://example.test:99999',
                        'https://example.test:0', 'https://example.test\\@evil.test',
                        'https://example.test\n', 'https://%65xample.test']:
                with self.subTest(url=url), self.assertRaises(ValueError):
                    b._root(url)
        self.assertEqual(b._root('https://example.test:443/'), 'https://example.test:443')
        self.assertEqual(b._root('https://example.test/v1'), 'https://example.test')
        self.assertEqual(b._root('http://100.64.0.10:3000/v1'), 'http://100.64.0.10:3000')
        self.assertEqual(b._root('http://127.0.0.1:3000'), 'http://127.0.0.1:3000')
        with patch.object(b.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('100.64.0.10', 0))]):
            self.assertEqual(b._root('http://api-internal.example.test:3000/v1'), 'http://api-internal.example.test:3000')

    def test_config_inheritance_and_fallback(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / 'config.yaml'
            cfg.write_text('model:\n  base_url: http://100.64.0.10:3000/v1\n', encoding='utf-8')
            with patch.dict(os.environ, {'HERMES_HOME': td}, clear=True):
                self.assertEqual(b._config(), ('', 'http://100.64.0.10:3000/v1'))
            cfg.write_text('providers:\n  newapi:\n    api: https://example.test/v1\nmodel:\n  base_url: http://100.64.0.10:3000/v1\n', encoding='utf-8')
            with patch.dict(os.environ, {'HERMES_HOME': td, 'NEWAPI_BASE_URL': 'https://env.example/v1'}, clear=True):
                self.assertEqual(b._config(), ('', 'https://example.test/v1'))
            with patch.dict(os.environ, {'HERMES_HOME': td, 'BILLING_BASE_URL': 'https://override.example'}, clear=True):
                self.assertEqual(b._config(), ('', 'https://override.example'))
        with patch.dict(os.environ, {'HERMES_HOME': '/nonexistent', 'NEWAPI_BASE_URL': 'https://example.test/v1'}, clear=True):
            self.assertEqual(b._config(), ('', 'https://example.test/v1'))

    def test_redirect_refused(self):
        self.assertIsNone(b._NoRedirect().redirect_request(None, None, 302, '', {}, 'https://evil.test'))
        from urllib.error import HTTPError
        with patch.object(b, 'build_opener') as opener:
            opener.return_value.open.side_effect = HTTPError('https://example.test', 302, '', {}, None)
            with self.assertRaises(RuntimeError):
                b._get_json('https://example.test/api/user/self', 'secret')
            self.assertIsInstance(opener.call_args.args[0], b._NoRedirect)
            self.assertEqual(opener.return_value.open.call_count, 1)

    def test_mock_wallet_and_key(self):
        import asyncio
        responses = [{'success': True, 'data': {'quota': 200, 'used_quota': 50}},
                     {'success': True, 'data': {'quota_per_unit': 100}}]
        with patch.object(b, '_get_json', side_effect=responses) as get:
            result = b._fetch_wallet('https://example.test', 'wallet-secret')
        self.assertEqual(result, {'available': Decimal('2'), 'spent_total': Decimal('.5')})
        self.assertEqual(get.call_args_list[0].args, ('https://example.test/api/user/self', 'wallet-secret'))
        self.assertEqual(get.call_args_list[1].args, ('https://example.test/api/status', None))
        with patch.dict(os.environ, {'NEWAPI_BALANCE_PAT': 'x', 'BILLING_BASE_URL': 'https://example.test',
                                     'BILLING_BALANCE_INCLUDE_PRICES': 'true'}, clear=True), \
             patch.object(b, '_fetch_wallet', return_value=result):
            self.assertIn('не задан NEWAPI_API_KEY', asyncio.run(b._handle_balance('')))

    def test_no_secret_in_logs(self):
        with patch.object(b, '_get_json', side_effect=RuntimeError('secret-in-error')), \
             self.assertLogs(b.logger, level='WARNING') as logs:
            with self.assertRaises(b.PricesUnavailableError):
                b.fetch_dynamic_prices('https://example.test', 'secret-in-error')
        self.assertNotIn('secret-in-error', str(logs.output))

    def test_complex_token_formula_unknown(self):
        for expr in ['p * 1 + c * 2 + 3', 'tier("base", p * 1 + c * 2) * 5',
                     'p > 5 ? p * 1 + c * 2 : p * 3 + c * 4']:
            with self.subTest(expr=expr):
                rows = fetch([{'model_name': 'm', 'billing_expr': expr}])
                self.assertEqual(b.format_prices(rows)[-2:], ['m', '  формула тарифа не поддерживается'])


class PricesTest(unittest.TestCase):
    def test_fixed_any_model_and_zero(self):
        for name, price in [('arbitrary-model', '0.3'), ('free-model', '0')]:
            with self.subTest(name=name):
                rows = fetch([{'model_name': name, 'billing_mode': 'tiered_expr',
                               'billing_expr': f'tier("base", fixed({price}))'}])
                text = '\n'.join(b.format_prices(rows))
                self.assertNotIn('цена в тарифе не задана', text)
                self.assertIn(f'${price} за запрос', text)

    def test_sort_numeric_free_first_unknown_last(self):
        rows = [('unknown', '', '', ''), ('ten', '10', '20', ''),
                ('fixed', '0.3', '', b._FIXED_SUFFIX), ('two', '2', '3', ''),
                ('free', '0', '0', ''), ('same-input', '2', '2', '')]
        lines = b.format_prices(rows)
        names = [x for x in lines if x in {r[0] for r in rows} or x.startswith('fixed (')]
        self.assertEqual(names, ['free', 'fixed', 'same-input', 'two', 'ten', 'unknown'])
        self.assertEqual(rows[0][0], 'unknown')

    def test_fixed_field_and_expression_variants(self):
        cases = [({'quota_type': 1, 'model_price': '0.25'}, '0.25'),
                 ({'quota_type': 1, 'model_price': 0}, '0'),
                 ({'billing_expr': ' fixed( 1e-3 ) '}, '0.001'),
                 ({'billing_expr': ' tier( "other", fixed( .5 ) ) '}, '0.5')]
        for item, expected in cases:
            with self.subTest(item=item):
                rows = fetch([dict(item, model_name='any-name')])
                self.assertIn(f'${expected} за запрос', '\n'.join(b.format_prices(rows)))

    def test_invalid_or_variable_fixed_not_claimed_constant(self):
        cases = [({'quota_type': 1, 'model_price': v}, 'цена в тарифе не задана')
                 for v in [-1, 'NaN', 'Infinity', True, None, 'oops']] + [
            ({'billing_expr': 'fixed(0.3) * 2', 'quota_type': 1, 'model_price': 99}, 'формула тарифа не поддерживается'),
            ({'billing_expr': 'p > 5 ? fixed(1) : fixed(2)'}, 'формула тарифа не поддерживается'),
            ({'billing_mode': 'tiered_expr', 'billing_expr': '', 'quota_type': 1, 'model_price': 99}, 'цена в тарифе не задана'),
        ]
        for item, expected in cases:
            with self.subTest(item=item):
                rows = fetch([dict(item, model_name='bad')])
                self.assertEqual(b.format_prices(rows)[-1], f'  {expected}')

    def test_token_prices_preserved(self):
        rows = fetch([{'model_name': 'chat', 'billing_expr': 'tier("base", p * 0.1 + c * 0.2)'}])
        self.assertEqual(rows, [('chat', '0.1', '0.2', '')])
        self.assertIn('  0.1 / 0.2', b.format_prices(rows))

    def test_compact_layout(self):
        rows = [('chat', '0.1', '1.5', ''), ('nano', '0.3', '', b._FIXED_SUFFIX),
                ('image-model', '5', '30', ' (изображения, по токенам)')]
        self.assertEqual(b.format_prices(rows), [
            '', 'Цены моделей, USD',
            'Токены: вход / выход за 1 млн', 'Фикс: за запрос', '',
            'chat', '  0.1 / 1.5', 'nano', '  $0.3 за запрос',
            'image-model', '  5 / 30'])

    def test_pricing_uses_wallet_pat(self):
        with patch.object(b, '_config', return_value=('wallet-pat', 'https://example.test')), patch.object(
            b, '_get_json', side_effect=[{'data': [{'id': 'chat'}]}, {'success': True, 'data': []}]
        ) as get:
            b.fetch_dynamic_prices('https://example.test', 'model-key')
        self.assertEqual(get.call_args_list[0].args[1], 'model-key')
        self.assertEqual(get.call_args_list[1].args[1], 'wallet-pat')

    def test_pricing_failure_preserves_balance(self):
        import asyncio
        with patch.object(b, '_config', return_value=('wallet-pat', 'https://example.test')), patch.dict(
            os.environ, {'NEWAPI_API_KEY': 'model-key', 'BILLING_BALANCE_INCLUDE_PRICES': 'true'}
        ), patch.object(b, '_fetch_wallet', return_value={'available': Decimal('2')}), patch.object(
            b, '_get_json', side_effect=[{'data': [{'id': 'chat'}]}, RuntimeError('401')]
        ):
            text = asyncio.run(b._handle_balance(''))
        self.assertIn('Остаток кошелька: $2.00', text)
        self.assertIn('Тарифы временно недоступны', text)
        self.assertNotIn('цена в тарифе не задана', text)

    def test_wallet_report_contract(self):
        import asyncio
        with patch.object(b, '_config', return_value=('test', 'https://example.test')), patch.object(
            b, '_fetch_wallet', return_value={'available': Decimal('2'), 'spent_total': Decimal('1')}
        ):
            report = asyncio.run(b.fetch_balance_report())
        self.assertEqual(report['available_to_spend'], '2.0000000000')
        self.assertNotIn('Цены моделей', report['formatted'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
