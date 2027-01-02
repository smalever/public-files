import asyncio
import importlib.util
import os
import unittest
from pathlib import Path
from unittest.mock import call, patch

spec = importlib.util.spec_from_file_location('balance', Path(__file__).with_name('__init__.py'))
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)

ORIGIN = 'https://example.test'
CONFIG = {'NEWAPI_BALANCE_PAT': 'wallet-pat', 'BILLING_BASE_URL': ORIGIN}
PRICES = {'NEWAPI_API_KEY': 'model-key', 'BILLING_BALANCE_INCLUDE_PRICES': 'true'}
WALLET_RESPONSES = (
    {'success': True, 'data': {'quota': 200, 'used_quota': 100}},
    {'success': True, 'data': {'quota_per_unit': 100}},
)
WALLET_CALLS = [call(f'{ORIGIN}/api/user/self', 'wallet-pat'), call(f'{ORIGIN}/api/status', None)]


def fetch(items):
    responses = [{'data': [{'id': x['model_name']} for x in items]}, {'data': items}]
    with patch.dict(os.environ, CONFIG, clear=True), patch.object(b, '_get_json', side_effect=responses):
        return b.fetch_dynamic_prices(ORIGIN, 'test-key')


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

    def test_additive_rates_show_only_base_token_prices(self):
        cases = [
            ('opus', 'tier("base", p * 4 + c * 20 + cr * 0.2 + cc * 5 + img * 4 + img_cr * 0.2)',
             '  4 / 20 $'),
            ('sonnet', 'tier("base", p * 2 + c * 10 + cr * 0.1 + cc * 2.5 + cc1h * 4 + img * 2 + img_cr * 0.1)',
             '  2 / 10 $'),
            ('zero-base', 'tier("base", p * 0 + c * 0 + cc * 5)',
             '  0 / 0 $'),
            ('zero-extras', 'cc * 0 + c * .2 + p * 1e+0',
             '  1 / 0.2 $'),
            ('random-free', 'tier("base", p * 0 + c * 0)', '  0 / 0'),
        ]
        for name, expr, expected in cases:
            with self.subTest(name=name):
                rows = fetch([{'model_name': name, 'billing_mode': 'tiered_expr', 'billing_expr': expr}])
                self.assertEqual(b.format_prices(rows)[-2:], [name, expected])

    def test_audio_and_image_extras_show_text_rates_with_one_legend(self):
        models = [
            ('gemini-3.8-flash-tiered', 'p * 0.75 + c * 3.75 + cr * 0.075 + img * 0.75 + img_cr * 0.075 + ai * 0.375', '0.75 / 3.75'),
            ('hydrogen', 'p * 1.5 + c * 7.5 + ai * 0.375', '1.5 / 7.5'),
            ('helium', 'p * 1.5 + c * 7.5 + ai * 0.375', '1.5 / 7.5'),
            ('neon', 'p * 3 + c * 15 + ai * 0.375', '3 / 15'),
            ('gpt-image-fixture-1', 'p * 5 + c * 8 + img * 8 + img_o * 30', '5 / 8'),
            ('gpt-image-fixture-2', 'p * 5 + c * 8 + img * 8 + img_o * 30', '5 / 8'),
        ]
        rows = fetch([{'model_name': name, 'billing_expr': f'tier("base", {body})'}
                      for name, body, _ in models])
        lines = b.format_prices(rows)
        for name, _, rates in models:
            with self.subTest(model=name):
                self.assertIn(name, lines)
                self.assertEqual(lines[lines.index(name) + 1], f'  {rates} $')
        self.assertEqual([line for line in lines if line.startswith('$')],
                         ['$ Базовые ставки текста; доп. компоненты не показаны.'])
        self.assertNotIn('0.375', '\n'.join(lines))

    def test_balance_shows_both_gpt_threshold_branches(self):
        cases = [
            ('gpt-6.2-sol', '1', '5', '2', '7.5'),
            ('gpt-6.3-astra', '8', '40', '16', '60'),
            ('gpt-6.2-astra', '8', '40', '16', '60'),
            ('gpt-6.1-terra', '0.5', '2.5', '1', '3.75'),
            ('gpt-6-luna', '0.03', '0.2', '0.1', '0.375'),
        ]
        data = []
        for name, p0, c0, p1, c1 in cases:
            # Only sol's full coefficients were supplied; others are shape fixtures.
            cache12 = '' if name == 'gpt-6-luna' else ' + cc12h * 2.5'
            data.append({'model_name': name, 'billing_mode': 'tiered_expr', 'billing_expr':
                         f'len <= 272000 ? tier("0_272k", p * {p0} + cr * 0.05 + cc * 1.25'
                         f'{cache12} + c * {c0} + img * {p0} + img_cr * 0.05) : '
                         f'tier("272k_plus", p * {p1} + cr * 0.1 + cc * 2.5 + cc12h * 5'
                         f' + c * {c1} + img * {p1} + img_cr * 0.1)'})
        responses = (*WALLET_RESPONSES, {'data': [{'id': x['model_name']} for x in data]}, {'data': data})
        with patch.dict(os.environ, CONFIG | PRICES, clear=True), patch.object(
            b, '_get_json', side_effect=responses
        ) as get:
            text = asyncio.run(b._handle_balance(''))
        self.assertEqual(get.call_args_list, WALLET_CALLS + [
            call(f'{ORIGIN}/v1/models', 'model-key', timeout=5),
            call(f'{ORIGIN}/api/pricing', 'wallet-pat', timeout=5),
        ])
        self.assertIn('Остаток кошелька: $2.00', text)
        for name, p0, c0, p1, c1 in cases:
            with self.subTest(model=name):
                self.assertIn(f'{name}\n  len ≤ 272 000: {p0} / {c0}; > 272 000: {p1} / {c1} $', text)
        self.assertEqual(text.count('$ Базовые ставки текста; доп. компоненты не показаны.'), 1)

    def test_threshold_uses_literal_and_preserves_zero(self):
        rows = fetch([{'model_name': 'zero-below', 'billing_expr':
                       'len <= 19 ? tier("label_999", p * 0 + c * 0) : tier("b", p * 0 + c * 0.0001234)'}])
        self.assertEqual(b.format_prices(rows)[-2:],
                         ['zero-below', '  len ≤ 19: 0 / 0; > 19: 0 / 0.0001234'])

    def test_rates_trim_only_insignificant_zeros_and_mark_extras_in_upper_branch(self):
        rows = fetch([{'model_name': 'mixed', 'billing_expr': 'len<=272000?'
                       'tier("lower", p * 0.000 + c * 1.5000):'
                       'tier("upper", p * 2.000 + c * 10.000 + cc12h * 0)'}])
        self.assertEqual(b.format_prices(rows)[-2:],
                         ['mixed', '  len ≤ 272 000: 0 / 1.5; > 272 000: 2 / 10 $'])

    def test_unsafe_expressions_fail_closed_for_the_whole_row(self):
        simple = 'tier("ok", p * 0 + c * 0)'
        for expr in (
            f'len < 272000 ? {simple} : {simple}',
            f'len <= -1 ? {simple} : {simple}',
            f'len <= 000019 ? {simple} : {simple}',
            f'len <= 9999999999 ? {simple} : {simple}',
            f'len <= 272000 ? {simple} : p * 1 + c * 2',
            f'len <= 272000 ? {simple} : tier("b", p * 1 + ai * 2)',
            f'len <= 272000 ? {simple} : tier("b", p * 1 + c * 2 + cc12h * 0 + cc12h * 0)',
            f'len <= 272000 ? tier("a", p * 0 + c * 0 + ai * -3) : {simple}',
            f'len <= 272000 ? {simple} : tier("b", p * 0 + c * 0 + img_o * 0e100)',
            f'len <= 272000 ? {simple} : tier("b", p * 0 + c * 0 + ao * 1)',
            f'len <= 272000 ? {simple} : __import__("no_execution")',
            f'len <= 272000 ? {simple} : {simple}; trailing',
            f'len <= 272000 ? {simple} : len <= 300000 ? {simple} : {simple}',
            f'len <= 272000 ? {simple} : tier("x", fixed(0))',
            f'len <= 272000 ? {simple} : {simple}' + ' ' * 1024,
            'tier("x\nspoof", p * 0 + c * 0)',
            'tier("x\nspoof", fixed(0))',
            'fixed(0)' + ' ' * 1024,
            'fixed(1e2048)', 'fixed(0e-2048)', f'fixed({"9" * 65})',
        ):
            with self.subTest(expr=expr[:100]):
                rows = fetch([
                    {'model_name': 'good', 'billing_expr': 'fixed(0)'},
                    {'model_name': 'bad', 'billing_expr': expr, 'quota_type': 1, 'model_price': 99},
                ])
                self.assertEqual(b.format_prices(rows)[-4:], [
                    'good', '  $0 за запрос', 'bad', '  формула тарифа не поддерживается',
                ])

    def test_catalog_fixed_field_cannot_expand_unbounded_number(self):
        rows = fetch([{'model_name': 'huge', 'quota_type': 1, 'model_price': '1e2048'}])
        self.assertEqual(b.format_prices(rows)[-2:], ['huge', '  цена в тарифе не задана'])

    def test_unsupported_expression_does_not_hide_other_tariffs_or_fall_back_to_fixed(self):
        for expr in (
            'p * 1 + c * 2 + p * 3', 'p * 1 + c * 2 + cc * 1 + cc * 2',
            'p * 1 + c * 2 + x * 3', 'p * 1 + c * 2 + cc * -3',
            'p * 1 + c * 2 + cc * NaN', 'p * 1 + c * 2 + cc * 2 * 3',
            'p * 1 + c * 2 +', 'p * 1 + c * 2 + 3', 'p * 1 + cc * 2',
            'p * 1 - c * 2', 'tier("base", p * 1 + c * 2) * 5',
            'p > 5 ? tier("base", p * 1 + c * 2) : tier("other", p * 3 + c * 4)',
            'tier("base", tier("inner", p * 1 + c * 2))', 'p * 1e1000000000 + c * 2',
            'p * 1 + c * 2 + cc * 1e999999999999999999999', {'p': 1, 'c': 2}, 0,
        ):
            with self.subTest(expr=expr):
                rows = fetch([
                    {'model_name': 'valid', 'billing_expr': 'p * 1 + c * 2'},
                    {'model_name': 'absent'},
                    {'model_name': 'unknown', 'billing_expr': expr, 'quota_type': 1, 'model_price': 99},
                ])
                self.assertEqual(b.format_prices(rows)[-6:], [
                    'valid', '  1 / 2', 'absent', '  цена в тарифе не задана',
                    'unknown', '  формула тарифа не поддерживается',
                ])

    def test_compact_layout(self):
        rows = [('chat', '0.1', '1.5', ''), ('nano', '0.3', '', b._FIXED_SUFFIX),
                ('image-model', '5', '30', ' (изображения, по токенам)')]
        self.assertEqual(b.format_prices(rows), [
            '', 'Цены моделей, USD',
            'Токены: вход / выход за 1 млн', 'Фикс: за запрос', '',
            'chat', '  0.1 / 1.5', 'nano', '  $0.3 за запрос',
            'image-model', '  5 / 30'])

    def test_pricing_uses_wallet_pat(self):
        responses = [{'data': [{'id': 'chat'}]}, {'success': True, 'data': []}]
        with patch.dict(os.environ, CONFIG, clear=True), patch.object(b, '_get_json', side_effect=responses) as get:
            b.fetch_dynamic_prices(ORIGIN, 'model-key')
        self.assertEqual(get.call_args_list, [
            call(f'{ORIGIN}/v1/models', 'model-key', timeout=5),
            call(f'{ORIGIN}/api/pricing', 'wallet-pat', timeout=5),
        ])

    def test_pricing_failure_preserves_balance(self):
        responses = (*WALLET_RESPONSES, {'data': [{'id': 'chat'}]}, RuntimeError('401'))
        with patch.dict(os.environ, CONFIG | PRICES, clear=True), patch.object(
            b, '_get_json', side_effect=responses
        ) as get, self.assertLogs(b.logger, level='WARNING'):
            text = asyncio.run(b._handle_balance(''))
        self.assertEqual(get.call_args_list, WALLET_CALLS + [
            call(f'{ORIGIN}/v1/models', 'model-key', timeout=5),
            call(f'{ORIGIN}/api/pricing', 'wallet-pat', timeout=5),
        ])
        self.assertIn('Остаток кошелька: $2.00', text)
        self.assertIn('Тарифы временно недоступны', text)
        self.assertNotIn('цена в тарифе не задана', text)

    def test_wallet_report_contract(self):
        with patch.dict(os.environ, CONFIG | PRICES, clear=True), patch.object(
            b, '_get_json', side_effect=WALLET_RESPONSES
        ) as get:
            report = asyncio.run(b.fetch_balance_report())
        self.assertEqual(get.call_args_list, WALLET_CALLS)
        self.assertEqual(set(report), {'available_to_spend', 'formatted'})
        self.assertEqual(report['available_to_spend'], '2.0000000000')
        self.assertIn('Остаток кошелька: $2.00', report['formatted'])
        self.assertNotIn('Цены моделей', report['formatted'])

    def test_command_omits_prices_without_explicit_opt_in(self):
        config = CONFIG | {'NEWAPI_API_KEY': 'model-key'}
        with patch.dict(os.environ, config, clear=True), patch.object(
            b, '_get_json', side_effect=WALLET_RESPONSES
        ) as get:
            text = asyncio.run(b._handle_balance(''))
        self.assertEqual(get.call_args_list, WALLET_CALLS)
        self.assertIn('Остаток кошелька: $2.00', text)
        self.assertNotIn('Цены моделей', text)
        self.assertNotIn('Тарифы', text)

    def test_command_shows_prices_after_explicit_opt_in(self):
        responses = (*WALLET_RESPONSES, {'data': [{'id': 'chat'}]},
                     {'success': True, 'data': [{'model_name': 'chat', 'billing_expr': 'p * 0.1 + c * 0.2'}]})
        with patch.dict(os.environ, CONFIG | PRICES, clear=True), patch.object(
            b, '_get_json', side_effect=responses
        ) as get:
            text = asyncio.run(b._handle_balance(''))
        self.assertEqual(get.call_args_list, WALLET_CALLS + [
            call(f'{ORIGIN}/v1/models', 'model-key', timeout=5),
            call(f'{ORIGIN}/api/pricing', 'wallet-pat', timeout=5),
        ])
        self.assertIn('Остаток кошелька: $2.00', text)
        self.assertIn('Цены моделей, USD', text)
        self.assertIn('chat\n  0.1 / 0.2', text)

    def test_command_and_report_reject_invalid_origin_before_http(self):
        for origin in ('http://example.test', 'https://example.test/api', ''):
            with self.subTest(origin=origin):
                config = {'NEWAPI_BALANCE_PAT': 'wallet-pat', 'BILLING_BASE_URL': origin}
                with patch.dict(os.environ, config, clear=True),                      patch.object(b, '_config_base_url', return_value=''),                      patch.object(b.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 0))]),                      patch.object(b, '_get_json') as get:
                    self.assertEqual(asyncio.run(b._handle_balance('')),
                                     'Баланс недоступен: проверьте адрес New API (config.yaml / BILLING_BASE_URL)')
                    with self.assertRaisesRegex(RuntimeError, 'проверьте адрес New API'):
                        asyncio.run(b.fetch_balance_report())
                get.assert_not_called()

    def test_image_output_split_formulas(self):
        data = [
            {
                'model_name': 'gemini-3.1-flash-image',
                'billing_mode': 'tiered_expr',
                'billing_expr': 'img_o > 0 ? tier("split", p * 0.5 + img * 0.5 + c * 3 + img_o * 60) : tier("fallback", p * 0.5 + img * 0.5 + c * 60)',
            },
            {
                'model_name': 'gemini-nano-banana-3',
                'billing_mode': 'tiered_expr',
                'billing_expr': 'img_o > 0 ? tier("split", p * 1.5 + img * 1.5 + c * 7.5 + img_o * 30) : tier("fallback", p * 1.5 + img * 1.5 + c * 30)',
            },
            {
                'model_name': 'img-no-extras',
                'billing_mode': 'tiered_expr',
                'billing_expr': 'img_o > 0 ? tier("split", p * 1 + c * 2 + img_o * 10) : tier("fallback", p * 1 + c * 10)',
            },
        ]
        rows = fetch(data)
        lines = b.format_prices(rows)
        self.assertIn('gemini-3.1-flash-image', lines)
        self.assertEqual(lines[lines.index('gemini-3.1-flash-image') + 1],
                         '  0.5 / 3; img_o: 60 (fallback: 0.5 / 60) $')
        self.assertEqual(lines[lines.index('gemini-nano-banana-3') + 1],
                         '  1.5 / 7.5; img_o: 30 (fallback: 1.5 / 30) $')
        self.assertEqual(lines[lines.index('img-no-extras') + 1],
                         '  1 / 2; img_o: 10 (fallback: 1 / 10)')
        self.assertEqual([line for line in lines if line.startswith('$')],
                         ['$ Базовые ставки текста; доп. компоненты не показаны.'])

    def test_image_output_split_unsafe_fail_closed(self):
        for expr in (
            'img_o > 0 ? tier("split", p * 0.5 + c * 3) : tier("fallback", p * 0.5 + c * 60)',
            'img_o > 0 ? tier("split", p * 0.5 + c * 3 + img_o * 60) : tier("fallback", p * 0.5 + c * 60 + img_o * 60)',
            'img_o >= 0 ? tier("split", p * 0.5 + c * 3 + img_o * 60) : tier("fallback", p * 0.5 + c * 60)',
            'img_o > 1 ? tier("split", p * 0.5 + c * 3 + img_o * 60) : tier("fallback", p * 0.5 + c * 60)',
            'img_o > 0 ? tier("split", p * 0.5 + c * 3 + img_o * 60) : fixed(1)',
        ):
            with self.subTest(expr=expr):
                rows = fetch([{'model_name': 'bad-img', 'billing_expr': expr, 'quota_type': 1, 'model_price': 99}])
                self.assertEqual(b.format_prices(rows)[-2:], ['bad-img', '  формула тарифа не поддерживается'])

    def test_command_inherits_internal_url_from_config_yaml(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / 'config.yaml'
            cfg.write_text('providers:\n  newapi:\n    api: http://api-internal.example.test:3000/v1\n', encoding='utf-8')
            with patch.dict(os.environ, {'NEWAPI_BALANCE_PAT': 'wallet-pat', 'HERMES_HOME': td}, clear=True),                  patch.object(b.socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('100.64.0.10', 0))]),                  patch.object(b, '_get_json', side_effect=WALLET_RESPONSES) as get:
                text = asyncio.run(b._handle_balance(''))
        self.assertEqual(get.call_args_list, [
            call('http://api-internal.example.test:3000/api/user/self', 'wallet-pat'),
            call('http://api-internal.example.test:3000/api/status', None),
        ])
        self.assertIn('Остаток кошелька: $2.00', text)


if __name__ == '__main__':
    unittest.main(verbosity=2)
