# Changelog

## 3.2.0
- Increase primary model attempts before switching to `telegram_multimodal_fallback` from 2 to 3 across audio, image, PDF, and YouTube branches.

## 3.1.0
- Add `telegram_multimodal_fallback` auxiliary task triggered after primary model attempts are exhausted.

## 3.0.1
- Require an explicit synchronous boolean authorization before media classification; reject incompatible gateway authorizers.
- Remove inactive pre-authorization sticker interception code.

## 3.0.0
- Require gateway authorization and an explicitly configured matching owner DM.
- Disable pre-authorization sticker adapter interception.
- Document external processing boundaries, helper limitation and add synthetic regressions.
- Add MIT license.
