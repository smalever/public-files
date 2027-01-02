"""Hermes /balance 3.3.1: user wallet via profile:read PAT, without LLM.

GET /api/user/self supplies quota and used_quota across all user keys.
GET /api/status supplies quota_per_unit. Daily spend is not available.
Model availability uses the model key; pricing uses the wallet profile:read PAT.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import socket
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, NamedTuple, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener

logger = logging.getLogger(__name__)

_PRICES_ENV = "BILLING_BALANCE_INCLUDE_PRICES"

_ERROR_MESSAGES = {
    401: "Авторизация в сервисе баланса не выполнена.",
    403: "Доступ к кошельку запрещён: проверьте PAT и scope profile:read.",
    503: "Сервис баланса временно недоступен. Повторите попытку позже.",
}


class BalanceResponseError(ValueError):
    """Raised when New API returns an unexpected response shape."""


class PricesUnavailableError(RuntimeError):
    """Pricing catalog could not be loaded or validated."""


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_INTERNAL_SUFFIXES = (".local", ".internal", ".lan", ".netbird.cloud")


def _is_internal_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if addr.is_private or addr.is_loopback or addr.is_link_local:
        return True
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return True
    return False


def _is_internal_host(hostname: str) -> bool:
    host = hostname.rstrip(".").lower()
    if not host:
        return False
    try:
        return _is_internal_ip(ipaddress.ip_address(host))
    except ValueError:
        pass
    if host == "localhost" or host.endswith(_INTERNAL_SUFFIXES):
        return True
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    addrs = []
    for info in infos:
        try:
            addrs.append(ipaddress.ip_address(info[4][0]))
        except (ValueError, IndexError):
            return False
    return bool(addrs) and all(_is_internal_ip(addr) for addr in addrs)


def _root(base_url: str) -> str:
    try:
        if (not base_url or any(ord(c) <= 32 or ord(c) == 127 for c in base_url)
                or any(c in base_url for c in "\\%?#")):
            raise ValueError
        parts = urlsplit(base_url)
        if (parts.scheme not in ("https", "http") or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.path not in ("", "/", "/v1", "/v1/")
                or parts.query or parts.fragment or parts.port == 0
                or parts.netloc.endswith(":")):
            raise ValueError
        if parts.scheme == "http" and not _is_internal_host(parts.hostname):
            raise ValueError
    except ValueError as error:
        raise ValueError("New API URL must be an HTTPS origin or internal HTTP origin without credentials") from error
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


def _number(quota: Any) -> Decimal:
    if isinstance(quota, bool) or not isinstance(quota, (int, float, str)):
        raise BalanceResponseError("quota must be numeric")
    try:
        value = Decimal(str(quota))
    except InvalidOperation as error:
        raise BalanceResponseError("quota is invalid") from error
    if not value.is_finite():
        raise BalanceResponseError("quota is not finite")
    return value


def _fmt(value: Decimal) -> str:
    return f"${value.quantize(Decimal('0.01'))}"


def _object(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise BalanceResponseError("object expected")
    return cast(dict[str, Any], value)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _get_json(url: str, key: str | None, timeout: float = 6, limit: int = 4_000_000) -> Any:
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = Request(url, headers=headers, method="GET")
    try:
        with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            if response.status != 200:
                raise BalanceResponseError("unexpected HTTP status")
            body = response.read(limit + 1)
    except HTTPError as error:
        raise RuntimeError(_ERROR_MESSAGES.get(error.code, _ERROR_MESSAGES[503])) from error
    except (TimeoutError, URLError, OSError) as error:
        raise RuntimeError(_ERROR_MESSAGES[503]) from error
    if len(body) > limit:
        raise BalanceResponseError("response too large")
    try:
        return json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BalanceResponseError("invalid JSON") from error


def _fetch_wallet(base_url: str, pat: str) -> Mapping[str, Any]:
    """Validate wallet and conversion rate without token statistics."""
    root = _root(base_url)
    wallet = _object(_get_json(f"{root}/api/user/self", pat))
    status = _object(_get_json(f"{root}/api/status", None))
    if wallet.get("success") is not True or status.get("success") is not True:
        raise BalanceResponseError("wallet or status not ok")
    data = _object(wallet.get("data"))
    rate = _number(_object(status.get("data")).get("quota_per_unit"))
    if rate <= 0:
        raise BalanceResponseError("quota_per_unit must be positive")
    used = _number(data.get("used_quota"))
    if used < 0:
        raise BalanceResponseError("used_quota must be nonnegative")
    return {
        "available": max(Decimal(0), _number(data.get("quota"))) / rate,
        "spent_total": used / rate,
    }


_NUM = r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_LABEL = r'"[A-Za-z0-9_. -]{1,64}"'
_TIER_SUM = rf'tier\(\s*{_LABEL}\s*,\s*([^()]*)\)'
_TIER = re.compile(rf'\s*{_TIER_SUM}\s*', re.ASCII)
_THRESHOLD = re.compile(
    rf'\s*len\s*<=\s*([1-9][0-9]{{0,8}}|0)\s*\?\s*{_TIER_SUM}\s*:\s*{_TIER_SUM}\s*', re.ASCII
)
_IMG_OUT_THRESHOLD = re.compile(
    rf'\s*img_o\s*>\s*0\s*\?\s*{_TIER_SUM}\s*:\s*{_TIER_SUM}\s*', re.ASCII
)
_TOKEN_TERM = re.compile(
    rf'\s*(p|c|cr|cc|cc1h|cc12h|img|img_cr|ai|img_o)\s*\*\s*({_NUM})\s*(\+|\Z)', re.ASCII
)
_FIXED = re.compile(
    rf'\s*(?:fixed\(\s*(?P<direct>{_NUM})\s*\)|'
    rf'tier\(\s*{_LABEL}\s*,\s*fixed\(\s*(?P<tier>{_NUM})\s*\)\s*\))\s*', re.ASCII
)
_MAX_FORMULA_LENGTH = 1024
_MAX_RATE_LENGTH = 64
_MAX_RATE_EXPONENT = 64
_FIXED_SUFFIX = " (фиксированная цена)"
_BASE_ONLY = "base_only"
_UNSUPPORTED = "unsupported"


class _LengthTier(NamedTuple):
    limit: int
    above_input: str
    above_output: str
    has_extras: bool


class _ImageOutputTier(NamedTuple):
    img_out_rate: str
    fallback_input: str
    fallback_output: str
    has_extras: bool


_PriceRow = tuple[str, str, str, str | _LengthTier | _ImageOutputTier]


def _bounded_rate(value: Any) -> Decimal | None:
    if isinstance(value, str) and len(value) > _MAX_RATE_LENGTH:
        return None
    try:
        rate = _number(value)
    except BalanceResponseError:
        return None
    # Bound fixed-point rendering, including exponents on literal zeros.
    parts = rate.as_tuple()
    if rate < 0 or len(parts.digits) > _MAX_RATE_LENGTH or abs(parts.exponent) > _MAX_RATE_EXPONENT:
        return None
    return rate


def _format_rate(rate: Decimal) -> str:
    text = format(rate, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _sum_rate_map(body: str) -> dict[str, Decimal] | None:
    """Recognize a whole sum of distinct known fields, without evaluating it."""
    coefficients: dict[str, Decimal] = {}
    pos = 0
    while True:
        term = _TOKEN_TERM.match(body, pos)
        if term is None or term[1] in coefficients:
            return None
        coefficient = _bounded_rate(term[2])
        if coefficient is None:
            return None
        coefficients[term[1]] = coefficient
        if not term[3]:
            break
        pos = term.end()
    if "p" not in coefficients or "c" not in coefficients:
        return None
    return coefficients


def _sum_rates(body: str) -> tuple[str, str, bool] | None:
    """Recognize a whole sum of distinct known fields, without evaluating it."""
    coefficients = _sum_rate_map(body)
    if coefficients is None:
        return None
    return _format_rate(coefficients["p"]), _format_rate(coefficients["c"]), len(coefficients) > 2


def _token_rates(expr: str) -> tuple[str, str, str | _LengthTier | _ImageOutputTier] | None:
    if len(expr) > _MAX_FORMULA_LENGTH:
        return None
    threshold = _THRESHOLD.fullmatch(expr)
    if threshold:
        below, above = _sum_rates(threshold[2]), _sum_rates(threshold[3])
        if below is None or above is None:
            return None
        return below[0], below[1], _LengthTier(int(threshold[1]), above[0], above[1], below[2] or above[2])
    img_threshold = _IMG_OUT_THRESHOLD.fullmatch(expr)
    if img_threshold:
        split = _sum_rate_map(img_threshold[1])
        fallback = _sum_rate_map(img_threshold[2])
        if split is None or fallback is None or "img_o" not in split or "img_o" in fallback:
            return None
        has_extras = bool((split.keys() - {"p", "c", "img_o"}) or (fallback.keys() - {"p", "c"}))
        return (
            _format_rate(split["p"]),
            _format_rate(split["c"]),
            _ImageOutputTier(
                _format_rate(split["img_o"]),
                _format_rate(fallback["p"]),
                _format_rate(fallback["c"]),
                has_extras,
            ),
        )
    tier = _TIER.fullmatch(expr)
    rates = _sum_rates(tier[1] if tier else expr)
    if rates is not None:
        inp, out, extras = rates
        return inp, out, _BASE_ONLY if extras else ""
    return None


def _fixed_price(item: Mapping[str, Any], expr: Any, has_expr: bool) -> str | None:
    if item.get("billing_mode") == "tiered_expr" or has_expr:
        match = _FIXED.fullmatch(expr) if isinstance(expr, str) and len(expr) <= _MAX_FORMULA_LENGTH else None
        value = (match.group("direct") or match.group("tier")) if match else None
    elif item.get("quota_type") == 1:
        value = item.get("model_price")
    else:
        return None
    price = _bounded_rate(value)
    return format(price, "f") if price is not None else None


def fetch_dynamic_prices(base_url: str, user_key: str) -> list[_PriceRow]:
    """Available models with base token rates or constant USD per request."""
    root = _root(base_url)
    try:
        models = _object(_get_json(f"{root}/v1/models", user_key, timeout=5))
        allowed = [m.get("id") for m in models.get("data", []) if m.get("id")]
    except Exception as error:  # noqa: BLE001
        logger.warning("Failed to fetch /v1/models")
        raise PricesUnavailableError("Тарифы временно недоступны.") from error
    if not allowed:
        return []
    table: dict[str, tuple[str, str, str | _LengthTier | _ImageOutputTier]] = {}
    try:
        pat, _ = _config()
        if not pat:
            raise PricesUnavailableError("Pricing PAT not configured")
        pricing = _object(_get_json(f"{root}/api/pricing", pat, timeout=5))
        if pricing.get("success") is False or not isinstance(pricing.get("data"), list):
            raise PricesUnavailableError("Invalid pricing catalog")
        for item in pricing.get("data", []):
            expr = item.get("billing_expr")
            has_expr = expr is not None and expr != ""
            name = item.get("model_name")
            token = _token_rates(expr) if isinstance(expr, str) else None
            fixed = _fixed_price(item, expr, has_expr)
            if name and fixed is not None:
                table[name] = (fixed, "", _FIXED_SUFFIX)
            elif name and token:
                table[name] = token
            elif name and has_expr:
                table.setdefault(name, ("", "", _UNSUPPORTED))
    except Exception as error:  # noqa: BLE001
        logger.warning("Failed to fetch New API pricing")
        raise PricesUnavailableError("Тарифы временно недоступны.") from error
    return [(m, *table[m]) if m in table else (m, "", "", "") for m in allowed]


def format_prices(prices: list[_PriceRow]) -> list[str]:
    def sort_key(row: _PriceRow) -> tuple[Any, ...]:
        model, inp, out, _ = row
        return (not bool(inp or out), Decimal(inp or out or '0'), Decimal(out or '0'), model.casefold())

    lines = ["", "Цены моделей, USD", "Токены: вход / выход за 1 млн", "Фикс: за запрос"]
    if any(suffix == _BASE_ONLY or (isinstance(suffix, (_LengthTier, _ImageOutputTier)) and suffix.has_extras)
           for _, _, _, suffix in prices):
        lines.append("$ Базовые ставки текста; доп. компоненты не показаны.")
    lines.append("")
    for model, inp, out, suffix in sorted(prices, key=sort_key):
        lines.append(model)
        if suffix == _FIXED_SUFFIX and inp:
            lines.append(f"  ${inp} за запрос")
        elif isinstance(suffix, _LengthTier):
            limit = f"{suffix.limit:,}".replace(",", " ")
            marker = " $" if suffix.has_extras else ""
            lines.append(f"  len ≤ {limit}: {inp} / {out}; "
                         f"> {limit}: {suffix.above_input} / {suffix.above_output}{marker}")
        elif isinstance(suffix, _ImageOutputTier):
            marker = " $" if suffix.has_extras else ""
            lines.append(f"  {inp} / {out}; img_o: {suffix.img_out_rate} "
                         f"(fallback: {suffix.fallback_input} / {suffix.fallback_output}){marker}")
        elif suffix == _BASE_ONLY:
            lines.append(f"  {inp} / {out} $")
        elif inp or out:
            lines.append(f"  {inp} / {out}")
        elif suffix == _UNSUPPORTED:
            lines.append("  формула тарифа не поддерживается")
        else:
            lines.append("  цена в тарифе не задана")
    return lines


def format_balance(payload: Mapping[str, Any], prices: list[_PriceRow], *, with_prices: bool = False) -> str:
    net = payload["available"]
    lines = [
        "Баланс (USD)",
        f"Остаток кошелька: {_fmt(net)}",
        f"Актуально на: {datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')}",
    ]
    if net <= 0:
        lines.append("Пополните кошелёк: запросы к моделям будут отклонены.")
    if with_prices:
        lines.extend(format_prices(prices))
    return "\n".join(lines)


def _prices_enabled() -> bool:
    return os.environ.get(_PRICES_ENV, "").strip().lower() == "true"


def _config_base_url() -> str:
    home = Path(os.environ.get("HERMES_HOME") or "/opt/data")
    cfg_path = home / "config.yaml"
    if not cfg_path.is_file():
        return ""
    try:
        import yaml
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    providers = data.get("providers")
    if isinstance(providers, dict):
        newapi = providers.get("newapi")
        if isinstance(newapi, dict):
            api = newapi.get("api")
            if isinstance(api, str) and api.strip():
                return api.strip()
    model = data.get("model")
    if isinstance(model, dict):
        base_url = model.get("base_url")
        if isinstance(base_url, str) and base_url.strip():
            return base_url.strip()
    return ""


def _config() -> tuple[str, str]:
    pat = os.environ.get("NEWAPI_BALANCE_PAT", "").strip()
    base_url = (
        os.environ.get("BILLING_BASE_URL", "").strip()
        or _config_base_url()
        or os.environ.get("NEWAPI_BASE_URL", "").strip()
    )
    return pat, base_url


async def fetch_balance_report() -> dict[str, str]:
    """Validated balance snapshot for cron wrappers (no prices, no LLM).

    Returns `available_to_spend` (wallet USD, str, 10 decimals, nonnegative)
    and `formatted` (balance card).
    Raises RuntimeError / BalanceResponseError on unavailable or invalid data.
    """
    key, base_url = _config()
    if not key:
        raise RuntimeError("Баланс недоступен: не задан NEWAPI_BALANCE_PAT")
    try:
        _root(base_url)
    except ValueError as error:
        raise RuntimeError("Баланс недоступен: проверьте адрес New API (config.yaml / BILLING_BASE_URL)") from error
    payload = await asyncio.to_thread(_fetch_wallet, base_url, key)
    formatted = format_balance(payload, [], with_prices=False)
    return {
        "available_to_spend": format(payload["available"].quantize(Decimal("0.0000000001")), "f"),
        "formatted": formatted,
    }


async def _handle_balance(raw_args: str) -> str:
    if raw_args.strip():
        return "Использование: /balance"
    key, base_url = _config()
    if not key:
        return "Баланс недоступен: не задан NEWAPI_BALANCE_PAT"
    try:
        _root(base_url)
    except ValueError:
        return "Баланс недоступен: проверьте адрес New API (config.yaml / BILLING_BASE_URL)"
    try:
        payload = await asyncio.to_thread(_fetch_wallet, base_url, key)
        model_key = os.environ.get("NEWAPI_API_KEY", "").strip()
        prices = []
        if _prices_enabled() and not model_key:
            return format_balance(payload, [], with_prices=False) + "\n\nТарифы недоступны: не задан NEWAPI_API_KEY."
        if _prices_enabled() and model_key:
            try:
                prices = await asyncio.to_thread(fetch_dynamic_prices, base_url, model_key)
            except PricesUnavailableError:
                return format_balance(payload, [], with_prices=False) + "\n\nТарифы временно недоступны. Повторите попытку позже."
        return format_balance(payload, prices, with_prices=_prices_enabled())
    except RuntimeError:
        return _ERROR_MESSAGES[503]
    except BalanceResponseError:
        return "Сервис баланса вернул некорректный ответ."


def register(ctx: Any) -> None:
    ctx.register_command(
        "balance",
        handler=_handle_balance,
        description="Показать текущий баланс без обращения к LLM",
    )
