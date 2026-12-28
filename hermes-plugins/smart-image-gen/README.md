# smart-image-gen

Hermes plugin for image generation and editing. Requires a compatible Hermes plugin API, Python, httpx and Pillow, plus a compatible New API service and the listed models. Configure `NEWAPI_BASE_URL` explicitly and `NEWAPI_API_KEY` as a secret, or configure the New API provider in Hermes. No endpoint is supplied by default.

## Data boundaries
Configure an HTTPS API base including the service's API prefix (typically `https://example.com/v1`); the plugin appends `/models`, `/images/generations`, `/images/edits`, or `/chat/completions`. Embedded credentials, query strings and fragments are rejected. This validates URL structure, not whether a configured provider is trustworthy. Prompts and reference image bytes are sent to that provider. `/img_model` status/list/help also makes a best-effort authenticated model-list network request. Remote reference URLs may be fetched subject to Hermes URL-safety support. Provider-returned image URLs are not fetched; inline image data is required. Local reference reads require Hermes file-safety support and fail closed when it is unavailable. Generated files and model preference are stored locally. Review provider retention, costs, URL destinations and consent before use.

## Tests
Run `PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s . -p 'test_*.py' -v` from this directory. Tests use synthetic inputs only.
