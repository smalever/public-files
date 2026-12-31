# Changelog

## 2.0.1
- Allow internal HTTP endpoints (private/loopback/link-local/CGNAT `100.64.0.0/10`, `localhost`, `.local`/`.internal`/`.lan`/`.netbird.cloud`, or DNS resolving strictly to internal IPs) while keeping public endpoints HTTPS-only.

## 2.0.0
- Require an explicitly configured API endpoint; remove deployment-specific defaults and examples.
- Add MIT license and synthetic endpoint regression test.
