# billing-balance

Hermes `/balance` command for a New API user wallet, without an LLM call. Output is in Russian and assumes the server's quota conversion represents USD.

Optional prices recognize a sum of `field * nonnegative number` terms, either bare or inside one `tier("name", ...)`, two-branch `len <= N ? tier("low", ...) : tier("high", ...)` formulas with one sum per branch, and `img_o > 0 ? tier("split", ...) : tier("fallback", ...)` image-output split formulas (where `split` includes `img_o` and `fallback` omits it). Each sum must include `p` and `c` and may include `cr`, `cc`, `cc1h`, `cc12h`, `img`, `img_cr`, `img_o`, and `ai`, with each field appearing at most once. Both branches of `len <= N` are shown (`len ≤ N` and `> N`), using the literal threshold, not the tier names. For `img_o > 0`, text rates, `img_o`, and fallback rates are shown. A `$` marks rates with other components in either branch: only base text rates (and `img_o` for split formulas) are displayed, even when both rates are zero. The command does not estimate the full charge or assume units for other components.

`fixed(number)`, optionally wrapped in one tier, and fixed `quota_type=1` model prices are also supported. The parser recognizes complete expressions without evaluating them. Formulas are limited to 1,024 characters; tier labels to 1–64 ASCII letters, digits, spaces, underscores, dots or hyphens; threshold literals to nine decimal digits without leading zeros; and fee literals to 64 characters with a stored decimal exponent between −64 and 64. Unsupported formulas are reported separately from missing prices and never fall back to a different fee. Verify pricing semantics with your provider.

## Prerequisites and installation

Requires a Hermes gateway with Python 3.10+ and plugin command registration support, and a compatible New API service. Copy this directory to your Hermes home `plugins/` directory, enable the plugin using your Hermes installation's plugin management, and restart the gateway if required. Follow your Hermes version's documentation for plugin loading and secret management.

Set `BILLING_BASE_URL` to your service's HTTPS origin (no path, query, or embedded credentials) and store `NEWAPI_BALANCE_PAT` securely in the gateway environment; the PAT needs wallet-owner `profile:read` access. No endpoint is configured by default. Requests do not follow redirects. Avoid exposing credentials in logs or chat. `/balance` performs live HTTP requests when invoked.

URL resolution (3.3.0): `BILLING_BASE_URL` (override) -> `config.yaml` (`providers.newapi.api`, then `model.base_url`) -> `NEWAPI_BASE_URL`. Trailing `/v1` is stripped to the origin. HTTPS is allowed for any valid host; HTTP is allowed only for internal hosts/IPs (private, loopback, link-local, NetBird/CGNAT `100.64.0.0/10`, `localhost`, `.local`/`.internal`/`.lan`/`.netbird.cloud`, or DNS resolving strictly to internal IPs).

Prices are disabled by default. To opt in, set `BILLING_BALANCE_INCLUDE_PRICES=true` and provide `NEWAPI_API_KEY` for model availability; pricing uses the wallet PAT. Check your service's privacy and pricing semantics first. The command can show a balance even if prices are unavailable.

## Tests

Run `python -m unittest discover -s . -p 'test*.py' -v` from this directory. Tests use synthetic values and mocked HTTP.

## Changelog

- 3.3.1: Support `img_o > 0 ? tier("split", ...) : tier("fallback", ...)` image-output split formulas (displaying text rates, `img_o`, and fallback rates, failing closed if `img_o` is missing in `split` or present in `fallback`).
- 3.2.2: Display both branches of supported `len <= N` formulas; recognize `ai`, `img_o`, and `cc12h`, with a shared legend for base text rates; bound fixed-price parsing and formatting.
- 3.2.1: Show base token rates for supported additive formulas with cache or image components; distinguish unsupported formulas from missing prices.
- 3.2.0: Initial public release; require an explicit HTTPS origin, disable redirects and make pricing opt-in.
