# Changelog

## 2.1.0
- Switch the Gemini image model from `gemini-3.1-flash-image` to `gemini-nano-banana-3` (Nano Banana 3); legacy pinned values fall back to `auto`.
- Enable `supports_transparent=True` on `gemini-nano-banana-3` by appending explicit RGBA PNG alpha transparency instructions to the prompt when `background="transparent"` is requested.

## 2.0.1
- Allow internal HTTP endpoints (private/loopback/link-local/CGNAT `100.64.0.0/10`, `localhost`, `.local`/`.internal`/`.lan`/`.netbird.cloud`, or DNS resolving strictly to internal IPs) while keeping public endpoints HTTPS-only.

## 2.0.0
- Require an explicitly configured API endpoint; remove deployment-specific defaults and examples.
- Add MIT license and synthetic endpoint regression test.
