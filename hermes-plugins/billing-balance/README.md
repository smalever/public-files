# billing-balance

Hermes `/balance` command for a New API user wallet, without an LLM call. Output is in Russian and assumes the server's quota conversion represents USD. Optional prices support only `p * number + c * number`, optionally wrapped in one `tier("name", ...)`, `fixed(number)` similarly wrapped, and fixed `quota_type=1` model prices. Other formulas are unknown, not estimates. Verify pricing semantics with your provider.

## Prerequisites and installation

Requires a Hermes gateway with Python 3.10+ and plugin command registration support, and a compatible New API service. Copy this directory to your Hermes home `plugins/` directory, enable the plugin using your Hermes installation's plugin management, and restart the gateway if required. Follow your Hermes version's documentation for plugin loading and secret management.

Set `BILLING_BASE_URL` to your service's HTTPS origin (no path, query, or embedded credentials) and store `NEWAPI_BALANCE_PAT` securely in the gateway environment; the PAT needs wallet-owner `profile:read` access. No endpoint is configured by default. Requests do not follow redirects. Avoid exposing credentials in logs or chat. `/balance` performs live HTTP requests when invoked.

Migration: if `NEWAPI_BASE_URL` contains an API path such as `/v1`, leave it unchanged for other consumers. Set `BILLING_BASE_URL` separately to the same service's HTTPS origin, omitting `/v1`. There is no fallback to `NEWAPI_BASE_URL`.

Prices are disabled by default. To opt in, set `BILLING_BALANCE_INCLUDE_PRICES=true` and provide `NEWAPI_API_KEY` for model availability; pricing uses the wallet PAT. Check your service's privacy and pricing semantics first. The command can show a balance even if prices are unavailable.

## Tests

Run `python -m unittest discover -s . -p 'test*.py' -v` from this directory. Tests use synthetic values and mocked HTTP.

## Changelog

- 3.2.0: Initial public release; require an explicit HTTPS origin, disable redirects and make pricing opt-in.
