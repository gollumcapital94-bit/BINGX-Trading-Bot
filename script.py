"""
Bot de trading para BingX (SHORT y LONG)
----------------------------------------
PASO 1  -> Gestión de posiciones abiertas (SOLO desde el disparador EXTERNO, cronjob.org;
           ya no existe el cron interno de GitHub):
             SHORT: la entrada va SIN Take Profit adjunto. Al primer toque de
                    SMA20(1h) POSTERIOR A LA APERTURA se coloca el Take Profit (LÍMITE)
                    en la EMA200(1h). Toque de EMA50(1h) POSTERIOR A LA APERTURA ->
                    ZONA DE BREAK EVEN: se coloca un STOP LOSS en el precio de entrada
                    (break even). Con el stop colocado la operación deja de contar como
                    operación en riesgo.
                    GRAN SLAM (anomaly + pérdida de volatilidad): el TP se coloca
                    igual (al tocar la SMA20(1h)) pero apuntando al MÍNIMO 4h guardado
                    en json/protective_orders.json (kind "GRAN_SLAM").
                    (Los toques anteriores a la apertura de la posición NO cuentan, y
                    tampoco la vela 1h dentro de la cual se abrió.)
             LONG : la entrada es una ORDEN LÍMITE en la SMA20(5m) y ya lleva un Take
                    Profit ADJUNTO (entrada + distancia entrada->EMA200(1h)).
                    ZONA DE BREAK EVEN cuando el precio sube desde la entrada la
                    distancia entrada->EMA50(1h): se coloca el STOP LOSS en el precio
                    de entrada (break even). Solo cuentan las velas 1h COMPLETAS
                    posteriores a la entrada. Mientras la orden límite no se llene, se
                    cancela si el precio rompe el máximo de 5m de la señal.
           TAKE PROFIT = ORDEN LÍMITE (TAKE_PROFIT con precio = gatillo): sin
           slippage. En el LONG, si BingX rechaza el TP adjunto como límite, se
           reintenta con TP adjunto a mercado y, en último caso, sin TP.
           STOP LOSS DE BREAK EVEN = orden STOP (stop-límite) con gatillo y precio
           iguales al precio de entrada. Si falla, se reintenta en la próxima corrida.
           VELAS DE LA GESTIÓN: BingX entrega como máximo ~1000 velas por llamada,
           así que la gestión (SHORT y LONG) PAGINA igual que el escáner
           (strat_short._fetch_ohlcv_paginated) y lee del mercado REAL.
PASOS 2-15 -> Escáner de nuevas entradas con strategy.py (Paso 9 = filtro de bordes de
           W%R en 1h para TODOS los patrones + semifiltro de pérdida de volatilidad;
           Paso 10 = volumen; Paso 11 = patrón 4h;
           Pasos 12-13 = singularidad; Paso 14 = apalancamiento y margen;
           Paso 15 = ejecución de la entrada).
           Margen (TODAS las entradas, SHORT y LONG): BINGX_LOW_RISK=true
           -> 5% del MARGEN LIBRE, false -> 10% del MARGEN LIBRE.
           TODAS las entradas LONG van con ORDEN LÍMITE en la SMA20(5m).
           Apalancamiento LONG: distancia del precio de entrada a la EMA200(5m).
           LÍMITE DE RIESGO: como máximo MAX_OPERACIONES_EN_RIESGO (3) operaciones
           "en riesgo" a la vez (SHORT + LONG juntos). Una operación deja de estar
           en riesgo cuando su stop de break even queda colocado.
           Las entradas pendientes (STOP-limit SHORT sin activar y límite LONG sin
           llenar) cuentan como en riesgo.
           Un par con una entrada SHORT pendiente (orden STOP-limit sin activar) tampoco
           se vuelve a abrir como SHORT mientras esa orden siga viva (evita duplicados).
           Si hay más señales que cupos, se abren en el orden en que salen del escáner.
EXTRA   -> El BARRIDO DE BALANCE ya NO vive en este bot: ahora lo hace el bot
           notificador (utils/notify_closed.py), que avisa por Telegram.

LECTURA DE MERCADO: el universo de símbolos y todo el escaneo se leen
SIEMPRE del mercado REAL (ver build_market_data_exchange()).

RESILIENCIA: utils/resilience.py añade reintentos con espera creciente a las
lecturas (error 100410 / límite de peticiones), repasa los pares que fallen en
el escáner y registra [DIAGNÓSTICO] cuando falla una llamada de escritura.

Variables de entorno:
    BINGX_API_KEY, BINGX_API_SECRET,
    BINGX_DEMO_SHORT, BINGX_DEMO_LONG,
    BINGX_LOW_RISK        (true = 5% | false = 10% del margen libre; por defecto true)
    RUN_GESTION_EXTERNA   (true = gestiona TP del SHORT y stop de break even; lo pone el workflow)

Dependencias: ccxt, pandas, numpy (ver utils/requirements.txt)
"""

import asyncio
import json
import logging
import os
import re
import sys

import pandas as pd
import ccxt.async_support as ccxt

from utils import strategy as strat_short
from utils.indicators import sma, ema
from utils import resilience

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("bingx_bot")

# ----------------------------------------------------------------------
# Configuración PASO 1 (gestión de TP / stop de break even)
# ----------------------------------------------------------------------
TIMEFRAME_TP = "1h"
SMA_TP_TRIGGER = 20   # toque de esta SMA(1h) dispara la colocación del TP del SHORT
EMA_FAST = 50
EMA_SLOW = 200

OHLCV_LIMIT_TP = 1000
EMA_WARMUP_CANDLES = 400
OHLCV_FETCH_LIMIT_TP = OHLCV_LIMIT_TP + EMA_WARMUP_CANDLES
MIN_CANDLES_TP = 1200

CLOSED_ORDER_STATES = ("canceled", "cancelled", "expired", "rejected")

# Máximo de operaciones EN RIESGO (sin stop de break even) a la vez, SHORT + LONG juntos.
MAX_OPERACIONES_EN_RIESGO = 3


def _env_flag(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "y")


def build_exchange(demo_mode: bool, label: str) -> "ccxt.bingx":
    """Conexión de CUENTA: posiciones, balance, TP/SL, apalancamiento y órdenes."""
    api_key = os.environ.get("BINGX_API_KEY")
    api_secret = os.environ.get("BINGX_API_SECRET")

    if not api_key or not api_secret:
        log.error("Faltan BINGX_API_KEY / BINGX_API_SECRET en las variables de entorno.")
        sys.exit(1)

    exchange = ccxt.bingx(
        {
            "apiKey": api_key,
            "secret": api_secret,
            "enableRateLimit": True,
            "options": {"defaultType": "swap"},
        }
    )

    if demo_mode:
        exchange.set_sandbox_mode(True)
        log.warning("=" * 70)
        log.warning("[%s] MODO DEMO (VST) ACTIVADO — las órdenes NO usan fondos reales.", label)
        log.warning("=" * 70)
    else:
        log.warning("[%s] MODO REAL ACTIVADO — las órdenes usarán fondos reales de la cuenta.", label)

    return exchange


def build_market_data_exchange(cuentas: list) -> "ccxt.bingx":
    """
    Conexión de MERCADO: TODA la lectura de mercado, SIEMPRE el mercado REAL.
    `cuentas` = lista de (exchange, demo).
    """
    for exchange, demo in cuentas:
        if not demo:
            log.info("Conexión de mercado: se reutiliza una cuenta que ya apunta a producción.")
            return exchange

    market_exchange = ccxt.bingx(
        {
            "apiKey": os.environ.get("BINGX_API_KEY"),
            "secret": os.environ.get("BINGX_API_SECRET"),
            "enableRateLimit": True,
            "options": {"defaultType": "swap"},
        }
    )
    log.info(
        "Las cuentas están en modo demo: se abrió una conexión adicional SIN sandbox, usada para "
        "TODA la lectura de mercado (símbolos, velas, indicadores, volumen) -- siempre el mercado REAL."
    )
    return market_exchange


FIAT_CURRENCY_CODES = {
    "USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD", "SGD", "HKD",
    "CNY", "CNH", "ZAR", "MXN", "TRY", "SEK", "NOK", "DKK", "PLN", "THB",
    "IDR", "INR", "KRW", "RUB", "BRL", "ILS", "AED", "SAR", "CZK", "HUF",
    "PHP", "MYR", "VND", "TWD", "CLP", "COP", "ARS", "EGP", "NGN", "PKR",
    "BDT", "LKR", "KES", "GHS", "UAH", "RON", "BGN", "HRK", "ISK", "QAR",
    "KWD", "BHD", "OMR", "JOD",
}

NON_CRYPTO_ID_PREFIXES = ("NC",)

_SYNTHETIC_UNDERLYING_RE = re.compile(r"^[A-Z]{1,10}2[A-Z]{2,6}$")


def _looks_like_forex_or_cfd(market: dict) -> bool:
    market_id = str(market.get("id") or "").upper()
    base = str(market.get("base") or "").upper()

    if market_id.startswith(NON_CRYPTO_ID_PREFIXES):
        return True
    if base in FIAT_CURRENCY_CODES:
        return True
    if _SYNTHETIC_UNDERLYING_RE.match(base):
        return True
    return False


async def get_usdt_futures_symbols(market_exchange: "ccxt.bingx") -> list[str]:
    """Solo perpetuos CRIPTO (swap) con quote/settle USDT; descarta forex/CFD."""
    markets = await market_exchange.load_markets()

    symbols = []
    excluded_non_crypto = []
    for symbol, market in markets.items():
        is_swap = market.get("swap") is True
        is_linear = market.get("linear") is True
        is_usdt = market.get("quote") == "USDT" and market.get("settle") == "USDT"
        is_active = market.get("active", True)

        if not (is_swap and is_linear and is_usdt and is_active):
            continue

        if _looks_like_forex_or_cfd(market):
            excluded_non_crypto.append(symbol)
            continue

        symbols.append(symbol)

    log.info("Pares de futuros USDT-M cripto detectados: %d", len(symbols))
    if excluded_non_crypto:
        log.warning(
            "Excluidos %d símbolos no-cripto (forex/CFD/índices/commodities/acciones sintéticas), ej: %s",
            len(excluded_non_crypto), excluded_non_crypto[:5],
        )
    return symbols


# ----------------------------------------------------------------------
# REGISTROS JSON
#   protective_orders.json         -> TP y stop de break even del SHORT (anti-duplicados)
#       kind "TP_ATTACHED"      : (ya no se crea para SHORT; se mantiene por compatibilidad
#                                 con registros antiguos)
#       kind "TP"               : orden de Take Profit colocada por el Paso 1
#       kind "BE"               : orden de Stop Loss de break even colocada por el Paso 1
#       kind "GRAN_SLAM"        : SHORT abierto como GRAN SLAM; guarda "min_4h" = precio
#                                 al que el Paso 1 debe apuntar el Take Profit
#       kind "RIESGO_ELIMINADO" : (ya no se crea; registros de la etapa sin stop)
#   long_take_profit_tracking.json -> seguimiento de la entrada y el TP del LONG
#   long_stop_loss_tracking.json   -> seguimiento del stop de break even del LONG
#       status "watching" | "placed" (stop colocado) | "riesgo_eliminado" (etapa sin stop)
# ----------------------------------------------------------------------
JSON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "json")
PROTECTORS_FILE = os.path.join(JSON_DIR, "protective_orders.json")
LONG_TP_FILE = os.path.join(JSON_DIR, "long_take_profit_tracking.json")
LONG_SL_FILE = os.path.join(JSON_DIR, "long_stop_loss_tracking.json")
JSON_FILES = (PROTECTORS_FILE, LONG_TP_FILE, LONG_SL_FILE)

# Estados del seguimiento LONG (long_stop_loss_tracking.json) que significan "ya no está en riesgo".
LONG_ESTADOS_SIN_RIESGO = ("placed", "riesgo_eliminado")

# Registros que se conservan mientras la entrada SHORT (STOP-limit) siga pendiente.
KINDS_ENTRADA_PENDIENTE = ("TP_ATTACHED", "GRAN_SLAM")


def _es_sandbox(exchange: "ccxt.bingx") -> bool:
    return bool(getattr(exchange, "isSandboxModeEnabled", False))


def _load_json_list(path: str) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except FileNotFoundError:
        return []
    except Exception as exc:
        log.error("No se pudo leer %s (%s); se usa una lista vacía.", os.path.basename(path), exc)
        return []


def _save_json_list(path: str, items: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, path)


def ensure_json_files() -> None:
    """Crea los archivos (con una lista vacía) si no existen."""
    for path in JSON_FILES:
        if not os.path.exists(path):
            try:
                _save_json_list(path, [])
                log.info("Archivo creado: json/%s", os.path.basename(path))
            except Exception as exc:
                log.error("No se pudo crear json/%s: %s", os.path.basename(path), exc)


def _buscar_protector(symbol: str, kind: str, demo: bool):
    for it in _load_json_list(PROTECTORS_FILE):
        if it.get("symbol") == symbol and it.get("kind") == kind and bool(it.get("demo")) == demo:
            return it
    return None


def _registrar_protector(exchange: "ccxt.bingx", symbol: str, kind: str, order_id, extra: dict | None = None) -> None:
    demo = _es_sandbox(exchange)
    try:
        items = [
            o for o in _load_json_list(PROTECTORS_FILE)
            if not (o.get("symbol") == symbol and o.get("kind") == kind and bool(o.get("demo")) == demo)
        ]
        rec = {
            "symbol": symbol, "kind": kind, "order_id": str(order_id),
            "created_ts": int(exchange.milliseconds()), "demo": demo,
        }
        if extra:
            rec.update(extra)
        items.append(rec)
        _save_json_list(PROTECTORS_FILE, items)
    except Exception as exc:
        log.error("No se pudo registrar la orden %s de %s en json/protective_orders.json: %s", kind, symbol, exc)


def _marcar_tp_adjunto_reemplazado(rec: dict) -> None:
    """Marca el TP adjunto como ya reemplazado para que no se repita el cambio."""
    try:
        demo = bool(rec.get("demo"))
        items = [
            o for o in _load_json_list(PROTECTORS_FILE)
            if not (o.get("symbol") == rec.get("symbol") and o.get("kind") == "TP_ATTACHED" and bool(o.get("demo")) == demo)
        ]
        rec["replaced"] = True
        items.append(rec)
        _save_json_list(PROTECTORS_FILE, items)
    except Exception as exc:
        log.error("No se pudo marcar el TP adjunto de %s como reemplazado: %s", rec.get("symbol"), exc)


def _borrar_protector(symbol: str, kind: str, demo: bool) -> None:
    try:
        items = [
            o for o in _load_json_list(PROTECTORS_FILE)
            if not (o.get("symbol") == symbol and o.get("kind") == kind and bool(o.get("demo")) == demo)
        ]
        _save_json_list(PROTECTORS_FILE, items)
    except Exception as exc:
        log.error("No se pudo borrar el registro %s de %s: %s", kind, symbol, exc)


async def _entrada_short_pendiente(exchange: "ccxt.bingx", symbol: str) -> bool:
    """True si hay una orden de ENTRADA SHORT (venta) aún abierta. Si no se puede verificar, True (conservar)."""
    try:
        open_orders = await exchange.fetch_open_orders(symbol)
    except Exception:
        return True
    for order in open_orders:
        info = order.get("info", {}) or {}
        o_position_side = str(info.get("positionSide") or order.get("positionSide") or "").upper()
        o_side = str(order.get("side") or info.get("side") or "").upper()
        if o_position_side == "SHORT" and o_side == "SELL":
            return True
    return False


async def limpiar_protectores_sin_posicion(exchange: "ccxt.bingx", symbols_abiertos: set[str]) -> None:
    """
    Borra los registros de los símbolos cuyo SHORT ya no está abierto, salvo los
    TP_ATTACHED / GRAN_SLAM cuya entrada (STOP-limit) todavía está pendiente de llenarse.
    """
    demo = _es_sandbox(exchange)
    try:
        items = _load_json_list(PROTECTORS_FILE)
        conservar = []
        for o in items:
            if bool(o.get("demo")) != demo or o.get("symbol") in symbols_abiertos:
                conservar.append(o)
            elif o.get("kind") in KINDS_ENTRADA_PENDIENTE and await _entrada_short_pendiente(exchange, o.get("symbol")):
                conservar.append(o)
        if len(conservar) != len(items):
            _save_json_list(PROTECTORS_FILE, conservar)
            log.info("Registro de órdenes protectoras: se limpiaron %d entrada(s) de posiciones ya cerradas.", len(items) - len(conservar))
    except Exception as exc:
        log.error("No se pudo limpiar json/protective_orders.json: %s", exc)


# --- Registros del LONG (una entrada por símbolo + modo demo/real) ---
def _track_find(path: str, symbol: str, demo: bool):
    for it in _load_json_list(path):
        if it.get("symbol") == symbol and bool(it.get("demo")) == demo:
            return it
    return None


def _track_upsert(path: str, rec: dict) -> None:
    try:
        demo = bool(rec.get("demo"))
        items = [
            o for o in _load_json_list(path)
            if not (o.get("symbol") == rec.get("symbol") and bool(o.get("demo")) == demo)
        ]
        items.append(rec)
        _save_json_list(path, items)
    except Exception as exc:
        log.error("No se pudo guardar el registro de %s en %s: %s", rec.get("symbol"), os.path.basename(path), exc)


def _track_delete(path: str, symbol: str, demo: bool) -> None:
    try:
        items = [
            o for o in _load_json_list(path)
            if not (o.get("symbol") == symbol and bool(o.get("demo")) == demo)
        ]
        _save_json_list(path, items)
    except Exception as exc:
        log.error("No se pudo borrar el registro de %s en %s: %s", symbol, os.path.basename(path), exc)


def _symbols_long_en_seguimiento(demo: bool) -> set[str]:
    return {o.get("symbol") for o in _load_json_list(LONG_TP_FILE) if bool(o.get("demo")) == demo}


def _px(exchange: "ccxt.bingx", symbol: str, price: float) -> float:
    """Redondea un precio a la precisión del símbolo; si falla, devuelve el precio tal cual."""
    try:
        return float(exchange.price_to_precision(symbol, price))
    except Exception:
        return float(price)


# ----------------------------------------------------------------------
# MEMORIA DE PARÁMETROS DE ENTRADA (json/entry_params.json)
#   Cuando BingX rechaza una forma de enviar la orden y otra sí la acepta, se
#   anota aquí (por modo demo/real) para probarla PRIMERO en la próxima entrada.
#   La memoria caduca a las MEMORIA_HORAS: pasado ese tiempo se vuelve al orden
#   preferido (así se detecta si BingX arregló la forma original).
#   Es silencioso: no genera avisos de Telegram.
# ----------------------------------------------------------------------
ENTRY_PARAMS_FILE = os.path.join(JSON_DIR, "entry_params.json")
MEMORIA_HORAS = 24


def _params_load() -> dict:
    try:
        with open(ENTRY_PARAMS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        log.warning("[Params] No se pudo leer entry_params.json (%s); se usa el orden por defecto.", exc)
        return {}


def _params_recordado(exchange: "ccxt.bingx", clave: str):
    """Nombre de la variante que funcionó la última vez (si la memoria no ha caducado)."""
    modo = "demo" if _es_sandbox(exchange) else "real"
    rec = (_params_load().get(modo) or {}).get(clave) or {}
    variante, ts = rec.get("variante"), rec.get("ts")
    if not variante or not ts:
        return None
    if int(exchange.milliseconds()) - int(ts) > MEMORIA_HORAS * 3_600_000:
        return None
    return variante


def _params_guardar(exchange: "ccxt.bingx", clave: str, variante: str) -> None:
    """Anota la variante que BingX aceptó (y la versión de ccxt) en json/entry_params.json."""
    try:
        modo = "demo" if _es_sandbox(exchange) else "real"
        data = _params_load()
        bloque = data.setdefault(modo, {})
        ahora = int(exchange.milliseconds())
        previo = bloque.get(clave) or {}
        try:
            import ccxt as _ccxt_base
            version = getattr(_ccxt_base, "__version__", None)
        except Exception:
            version = None
        bloque[clave] = {
            "variante": variante,
            "ts": ahora,
            "fecha_utc": pd.to_datetime(ahora, unit="ms", utc=True).strftime("%Y-%m-%d %H:%M"),
            "ccxt": version,
        }
        _save_json_dict(ENTRY_PARAMS_FILE, data)
        if previo.get("variante") != variante:
            log.info("[Params] %s (%s): BingX aceptó la variante '%s'; se recuerda para próximas entradas.",
                     clave, modo, variante)
    except Exception as exc:
        log.warning("[Params] No se pudo guardar entry_params.json: %s", exc)


def _save_json_dict(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, path)


# --- Aprendizaje silencioso: mientras el bot prueba variantes, los [DIAGNÓSTICO] de los
#     intentos fallidos NO se mandan a Telegram. Si TODAS fallan, sí se avisa (log.error).
import contextvars

_DIAG_SILENCIADO = contextvars.ContextVar("diag_silenciado", default=False)


class _FiltroDiagnosticoAprendizaje(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if _DIAG_SILENCIADO.get():
            return not record.getMessage().startswith("[DIAGNÓSTICO] Falló create_order")
        return True


logging.getLogger("bingx_bot.resilience").addFilter(_FiltroDiagnosticoAprendizaje())

_CODE_RE = re.compile(r'"code"\s*:\s*(\d+)')
_TIPOS_ORDEN_CONOCIDOS = ("TRIGGER_LIMIT", "TRIGGER_MARKET", "STOP_MARKET", "STOP",
                          "TAKE_PROFIT_MARKET", "TAKE_PROFIT")


def _params_error(exchange: "ccxt.bingx", clave: str, variante: str, exc: Exception) -> None:
    """Anota en entry_params.json el último error que dio cada variante (código y mensaje de BingX)."""
    try:
        modo = "demo" if _es_sandbox(exchange) else "real"
        data = _params_load()
        m = _CODE_RE.search(str(exc))
        ahora = int(exchange.milliseconds())
        data.setdefault(modo, {}).setdefault("errores", {}).setdefault(clave, {})[variante] = {
            "codigo": m.group(1) if m else type(exc).__name__,
            "mensaje": str(exc)[:300],
            "fecha_utc": pd.to_datetime(ahora, unit="ms", utc=True).strftime("%Y-%m-%d %H:%M"),
        }
        _save_json_dict(ENTRY_PARAMS_FILE, data)
    except Exception as e2:
        log.warning("[Params] No se pudo anotar el error en entry_params.json: %s", e2)


def _pista_tipo_en_error(exc: Exception, ya_probados: set):
    """Si el mensaje de BingX nombra un tipo de orden que aún no se probó, lo devuelve."""
    texto = str(exc).upper()
    for t in _TIPOS_ORDEN_CONOCIDOS:
        if t not in ya_probados and re.search(r"\b" + t + r"\b", texto):
            return t
    return None


def _ordenar_por_recordado(intentos: tuple, recordado) -> list:
    """Pone primero la variante recordada (el nombre es el primer elemento de cada intento)."""
    lista = list(intentos)
    if recordado:
        lista.sort(key=lambda it: 0 if it[0] == recordado else 1)  # sort estable
    return lista


# ----------------------------------------------------------------------
# PASO 1 (SHORT)
# ----------------------------------------------------------------------
async def get_open_positions(exchange: "ccxt.bingx", allowed_symbols: set[str], side: str | None = None) -> list[dict]:
    positions = await exchange.fetch_positions()

    open_positions = []
    for pos in positions:
        contracts = pos.get("contracts") or 0
        try:
            contracts = float(contracts)
        except (TypeError, ValueError):
            contracts = 0

        if contracts == 0 or pos.get("symbol") not in allowed_symbols:
            continue
        if side is not None and pos.get("side") != side:
            continue
        open_positions.append(pos)

    log.info(
        "Posiciones abiertas%s dentro del universo permitido: %d",
        f" ({side.upper()})" if side else "", len(open_positions),
    )
    return open_positions


def _find_first_ema_touch(highs: list[float], lows: list[float], line_series: pd.Series):
    for i in range(len(highs)):
        line_value = float(line_series.iloc[i])
        if lows[i] <= line_value <= highs[i]:
            return i
    return None


def _first_touch_after(closed: list, line_series: pd.Series, start_idx: int, since_ts: int):
    """Índice (en `closed`) del primer toque de la línea en velas que abren en/después de `since_ts`."""
    for i in range(max(start_idx, 0), len(closed)):
        if int(closed[i][0]) < since_ts:
            continue
        if closed[i][3] <= float(line_series.iloc[i]) <= closed[i][2]:
            return i
    return None


def _ts_entrada(position: dict):
    """
    Hora (ms) en que se abrió la posición, leída de la posición de BingX.
    None si no se puede determinar. Los toques de SMA20/EMA50 solo cuentan
    en velas que abren DESPUÉS de esta hora.
    """
    info = position.get("info") or {}
    for v in (position.get("timestamp"), info.get("createTime"), info.get("updateTime")):
        try:
            if v and int(float(v)) > 0:
                return int(float(v))
        except (TypeError, ValueError):
            continue
    return None


def _detalle_toque_sma20(touch_ts: int, sma20_value: float, ema200_now: float) -> str:
    """Texto para el aviso único del TP del SHORT: cuándo tocó la SMA20(1h) y a qué precio."""
    hora = pd.to_datetime(touch_ts, unit="ms", utc=True).strftime("%Y-%m-%d %H:%M")
    return f"tocó SMA20(1h) en {hora} UTC (SMA20={sma20_value:.6f}) | EMA200(1h)={ema200_now:.6f}"


def _tp_objetivo_short(symbol: str, position: dict, gran_slam: dict | None, ema200_now: float):
    """
    Precio al que se coloca el TP del SHORT y una etiqueta para el log.
    Normal: EMA200(1h) actual. GRAN SLAM: el mínimo 4h guardado al entrar (si sigue
    quedando por debajo de la entrada; si no, se usa la EMA200(1h)).
    """
    if gran_slam:
        try:
            minimo = float(gran_slam.get("min_4h") or 0)
            entrada = float(position.get("entryPrice") or 0)
        except (TypeError, ValueError):
            minimo, entrada = 0.0, 0.0
        if 0 < minimo < entrada:
            return minimo, "GRAN SLAM: TP al mínimo 4h"
        log.warning("%s [GRAN SLAM]: el mínimo 4h guardado (%s) no es válido frente a la entrada (%s); "
                    "se usa la EMA200(1h).", symbol, gran_slam.get("min_4h"), position.get("entryPrice"))
    return ema200_now, ""


async def _symbol_has_open_order(exchange: "ccxt.bingx", symbol: str, raw_order_type: str,
                                 position_side: str, close_side: str | None = None):
    """
    True/False según haya una orden abierta de ese tipo y lado de posición.
    None si NO se pudo verificar (los llamadores NO deben crear la orden).
    Para TAKE_PROFIT / TAKE_PROFIT_MARKET se acepta cualquier tipo que contenga "TAKE_PROFIT".
    """
    try:
        open_orders = await exchange.fetch_open_orders(symbol)
    except Exception as exc:
        log.warning("%s: no se pudieron obtener las órdenes abiertas para evitar duplicados (%s).", symbol, exc)
        return None

    for order in open_orders:
        info = order.get("info", {}) or {}
        o_type = str(info.get("type") or order.get("type") or "").upper().replace(" ", "_")
        o_position_side = str(info.get("positionSide") or order.get("positionSide") or "").upper()
        o_side = str(order.get("side") or info.get("side") or "").upper()

        if raw_order_type in ("TAKE_PROFIT_MARKET", "TAKE_PROFIT"):
            tipo_ok = "TAKE_PROFIT" in o_type
        else:
            tipo_ok = o_type == raw_order_type

        lado_ok = (not close_side) or (not o_side) or o_side == close_side.upper()

        if tipo_ok and o_position_side == position_side and lado_ok:
            return True
    return False


async def _cancelar_tp_abiertos(exchange: "ccxt.bingx", symbol: str, position_side: str, close_side: str) -> int:
    """Cancela los Take Profit abiertos del lado indicado. Devuelve cuántos canceló."""
    try:
        open_orders = await exchange.fetch_open_orders(symbol)
    except Exception as exc:
        log.warning("%s: no se pudieron leer las órdenes para cancelar el TP (%s).", symbol, exc)
        return 0
    cancelados = 0
    for order in open_orders:
        info = order.get("info", {}) or {}
        o_type = str(info.get("type") or order.get("type") or "").upper().replace(" ", "_")
        o_position_side = str(info.get("positionSide") or order.get("positionSide") or "").upper()
        o_side = str(order.get("side") or info.get("side") or "").upper()
        if "TAKE_PROFIT" in o_type and o_position_side == position_side.upper() and o_side == close_side.upper():
            try:
                await exchange.cancel_order(order["id"], symbol)
                cancelados += 1
                log.info("%s: Take Profit %s cancelado (id=%s).", symbol, position_side.upper(), order["id"])
            except Exception as exc:
                log.warning("%s: no se pudo cancelar el Take Profit %s: %s", symbol, order.get("id"), exc)
    return cancelados


async def _proteccion_existente(exchange: "ccxt.bingx", symbol: str, kind: str, raw_order_type: str):
    """
    Decide si YA hay un TP (kind="TP") o un stop de break even (kind="BE") para el SHORT.
    True (ya existe), False (no existe: crear) o None (no se pudo verificar).
    """
    nombre = "Take Profit" if kind == "TP" else "Stop Loss en break even"

    abierta = await _symbol_has_open_order(exchange, symbol, raw_order_type, "SHORT", close_side="BUY")
    if abierta is None:
        log.warning("%s: no se pudo verificar si ya existe el %s; NO se crea otro (se reintenta en la próxima corrida).", symbol, nombre)
        return None
    if abierta:
        log.info("%s: ya existe un %s abierto para SHORT, se omite (evita duplicados).", symbol, nombre)
        return True

    demo = _es_sandbox(exchange)
    registro = _buscar_protector(symbol, kind, demo)
    if registro:
        order_id = str(registro.get("order_id"))
        try:
            orden = await exchange.fetch_order(order_id, symbol)
            estado = str(orden.get("status") or "").lower()
        except Exception as exc:
            log.info(
                "%s: el registro indica que el %s ya se colocó (orden %s) y no se pudo confirmar su estado (%s); "
                "se omite para no duplicar.", symbol, nombre, order_id, exc,
            )
            return True
        if estado in CLOSED_ORDER_STATES:
            log.info("%s: la orden de %s registrada (%s) quedó '%s'; se vuelve a crear.", symbol, nombre, order_id, estado)
            _borrar_protector(symbol, kind, demo)
            return False
        log.info("%s: el registro indica %s ya colocado (orden %s, estado '%s'); se omite (evita duplicados).", symbol, nombre, order_id, estado)
        return True

    return False


async def set_take_profit(exchange: "ccxt.bingx", position: dict, tp_price: float,
                          motivo: str = "toque de SMA20(1h)", detalle_toque: str = "") -> bool:
    """
    Devuelve True si el TP quedó colocado (o ya existía), False si falló.
    TP LÍMITE (TAKE_PROFIT con precio = gatillo): se llena a tu precio o mejor, sin slippage.
    `detalle_toque`: cuándo tocó la SMA20(1h); va en el aviso único "Take Profit colocado".
    """
    symbol = position["symbol"]
    amount = abs(float(position.get("contracts") or 0))

    if amount <= 0:
        log.warning("Cantidad de contratos inválida para %s, se omite Take Profit.", symbol)
        return False

    existente = await _proteccion_existente(exchange, symbol, "TP", "TAKE_PROFIT")
    if existente is not False:
        return existente is True

    tp_price = _px(exchange, symbol, tp_price)
    tp_params = {
        "stopPrice": tp_price,
        "positionSide": "SHORT",
        "workingType": "CONTRACT_PRICE",
    }
    try:
        tp_order = await exchange.create_order(symbol, "TAKE_PROFIT", "buy", amount, tp_price, tp_params)
        log.info(
            "Take Profit colocado (%s): %s | SHORT | %sTP=%.6f (LÍMITE, sin slippage) | orden_id=%s",
            motivo, symbol, f"{detalle_toque} | " if detalle_toque else "", tp_price, tp_order.get("id"),
        )
        _registrar_protector(exchange, symbol, "TP", tp_order.get("id"))
        return True
    except Exception as exc:
        log.error("Error colocando Take Profit LÍMITE para %s: %s", symbol, exc)
        return False


async def set_break_even_stop_short(exchange: "ccxt.bingx", position: dict, detalle_toque: str = "") -> bool:
    """
    SHORT en zona de break even: coloca el STOP LOSS en el precio de entrada (break even).
    Orden STOP (stop-límite) de compra con gatillo y precio = entrada. Se registra como
    kind="BE" en json/protective_orders.json (anti-duplicados). Devuelve True si el stop
    quedó colocado (o ya existía), False si falló (se reintenta en la próxima corrida).
    """
    symbol = position["symbol"]
    amount = abs(float(position.get("contracts") or 0))
    try:
        entry_price = float(position.get("entryPrice") or 0)
    except (TypeError, ValueError):
        entry_price = 0.0

    if amount <= 0 or entry_price <= 0:
        log.warning("%s: entrada/cantidad inválidas, se omite el Stop Loss de break even.", symbol)
        return False

    existente = await _proteccion_existente(exchange, symbol, "BE", "STOP")
    if existente is not False:
        return existente is True

    be_price = _px(exchange, symbol, entry_price)
    be_params = {
        "stopPrice": be_price,
        "positionSide": "SHORT",
        "workingType": "CONTRACT_PRICE",
    }
    try:
        be_order = await exchange.create_order(symbol, "STOP", "buy", amount, be_price, be_params)
        log.info(
            "Stop Loss break even colocado: %s | SHORT | %s | stop loss=%.8f (precio de entrada) | orden_id=%s | "
            "ya no cuenta como operación en riesgo",
            symbol, detalle_toque or "llegó a la zona de break even", be_price, be_order.get("id"),
        )
        _registrar_protector(exchange, symbol, "BE", be_order.get("id"), {"entry_price": entry_price})
        return True
    except Exception as exc:
        log.error("Error colocando Stop Loss de break even para %s (SHORT): %s", symbol, exc)
        return False


async def process_position_tp(exchange: "ccxt.bingx", position: dict, run_gestion_externa: bool = True,
                              market_exchange: "ccxt.bingx | None" = None) -> None:
    """
    PASO 1 (SHORT), solo desde el disparador externo (`run_gestion_externa`):
      - Toque de SMA20(1h) -> Take Profit LÍMITE en la EMA200(1h) actual
        (GRAN SLAM: en el mínimo 4h guardado al entrar).
      - Toque de EMA50(1h) -> ZONA DE BREAK EVEN: Stop Loss en el precio de entrada.
      SOLO cuentan los toques en velas que abren DESPUÉS de la apertura de la posición
      (un toque anterior a la entrada, o dentro de la vela de la entrada, no dispara nada).
      (Si existiera un registro antiguo de TP adjunto, se conserva su lógica de reemplazo.)
    Las velas se leen del mercado REAL y PAGINADAS (BingX da ~1000 por llamada).
    """
    symbol = position["symbol"]
    if position.get("side") != "short":
        log.info("%s: posición no-SHORT (%s), se omite el Paso 1 (SHORT).", symbol, position.get("side"))
        return
    if not run_gestion_externa:
        log.info(
            "%s: gestión del SHORT (TP y stop de break even) omitida -- esta corrida no vino del "
            "disparador externo de cronjob.org (RUN_GESTION_EXTERNA=false).", symbol,
        )
        return
    try:
        ohlcv = await strat_short._fetch_ohlcv_paginated(
            market_exchange or exchange, symbol, TIMEFRAME_TP, OHLCV_FETCH_LIMIT_TP,
        )

        closed = ohlcv[:-1]
        if len(closed) < MIN_CANDLES_TP:
            log.warning("Datos insuficientes de OHLCV para %s (%d velas), se omite (TP / stop de break even).", symbol, len(closed))
            return

        closes = [c[4] for c in closed]

        close_series = pd.Series(closes, dtype="float64")
        sma20_series = sma(close_series, SMA_TP_TRIGGER)
        ema50_series = ema(close_series, EMA_FAST)
        ema200_series = ema(close_series, EMA_SLOW)
        ema200_now = float(ema200_series.iloc[-1])

        search_start_idx = len(closed) - OHLCV_LIMIT_TP

        demo = _es_sandbox(exchange)
        adjunto = _buscar_protector(symbol, "TP_ATTACHED", demo)

        # Precio objetivo del TP: EMA200(1h) normal, o el mínimo 4h si la operación es GRAN SLAM.
        gran_slam = _buscar_protector(symbol, "GRAN_SLAM", demo)
        tp_objetivo, tp_etiqueta = _tp_objetivo_short(symbol, position, gran_slam, ema200_now)

        # Hora de apertura de la posición: los toques solo cuentan DESPUÉS de ella.
        entry_ts = _ts_entrada(position)
        if entry_ts is None:
            log.warning("%s: no se pudo leer la hora de apertura de la posición; no se coloca TP ni stop "
                        "de break even en esta corrida (se reintenta en la próxima).", symbol)
            return

        # ---- Gatillo 1: toque de SMA20(1h) POSTERIOR A LA APERTURA -> Take Profit ----
        if adjunto and adjunto.get("replaced"):
            log.info("%s: el TP adjunto ya fue reemplazado tras el toque de SMA20(1h); no se repite.", symbol)

        elif adjunto:
            since_ts = int(adjunto.get("created_ts") or 0)
            idx = _first_touch_after(closed, sma20_series, search_start_idx, since_ts)
            if idx is not None:
                touch_ts = int(closed[idx][0])
                log.info(
                    "%s tocó SMA20(1h) DESPUÉS de la entrada (vela ts=%d, %s UTC). Reemplazando el TP adjunto "
                    "por uno nuevo en %.6f%s...",
                    symbol, touch_ts, pd.to_datetime(touch_ts, unit="ms", utc=True), tp_objetivo,
                    f" ({tp_etiqueta})" if tp_etiqueta else " (EMA200(1h) actual)",
                )
                await _cancelar_tp_abiertos(exchange, symbol, "SHORT", "BUY")
                detalle = _detalle_toque_sma20(touch_ts, float(sma20_series.iloc[idx]), ema200_now)
                if tp_etiqueta:
                    detalle += f" | {tp_etiqueta}={tp_objetivo:.6f}"
                ok = await set_take_profit(
                    exchange, position, tp_objetivo,
                    motivo="reemplazo tras toque de SMA20(1h)", detalle_toque=detalle,
                )
                if ok:
                    _marcar_tp_adjunto_reemplazado(adjunto)
            else:
                log.info(
                    "%s: aún no toca la SMA20(1h) después de la entrada [SMA20 actual=%.6f]; el TP adjunto sigue vigente.",
                    symbol, float(sma20_series.iloc[-1]),
                )

        else:
            touch_idx_full = _first_touch_after(closed, sma20_series, search_start_idx, entry_ts)
            if touch_idx_full is not None:
                touch_ts = int(closed[touch_idx_full][0])
                log.info(
                    "%s tocó SMA20(1h) DESPUÉS de abrir la posición, en la vela ts=%d (%s UTC) "
                    "[SMA20 en ese momento=%.6f]. TP objetivo=%.6f%s. Verificando/colocando Take Profit...",
                    symbol, touch_ts, pd.to_datetime(touch_ts, unit="ms", utc=True),
                    float(sma20_series.iloc[touch_idx_full]), tp_objetivo,
                    f" ({tp_etiqueta})" if tp_etiqueta else f" (EMA200(1h) actual={ema200_now:.6f})",
                )
                detalle = _detalle_toque_sma20(touch_ts, float(sma20_series.iloc[touch_idx_full]), ema200_now)
                if tp_etiqueta:
                    detalle += f" | {tp_etiqueta}={tp_objetivo:.6f}"
                await set_take_profit(
                    exchange, position, tp_objetivo,
                    motivo=f"toque de SMA20(1h) | {tp_etiqueta}" if tp_etiqueta else "toque de SMA20(1h)",
                    detalle_toque=detalle,
                )
            else:
                log.info(
                    "%s aún no ha tocado la SMA20(1h) después de abrir la posición [SMA20 actual=%.6f]",
                    symbol, float(sma20_series.iloc[-1]),
                )

        # ---- Gatillo 2: toque de EMA50(1h) POSTERIOR A LA APERTURA -> zona de break even -> Stop Loss en la entrada ----
        touch_idx_full = _first_touch_after(closed, ema50_series, search_start_idx, entry_ts)
        if touch_idx_full is not None:
            touch_ts = int(closed[touch_idx_full][0])
            hora = pd.to_datetime(touch_ts, unit="ms", utc=True).strftime("%Y-%m-%d %H:%M")
            ema50_touch = float(ema50_series.iloc[touch_idx_full])
            log.info(
                "%s tocó EMA50(1h) DESPUÉS de abrir la posición, en la vela ts=%d (%s UTC) "
                "[EMA50 en ese momento=%.6f]. Zona de break even: verificando/colocando Stop Loss...",
                symbol, touch_ts, hora, ema50_touch,
            )
            detalle = f"tocó EMA50(1h) en {hora} UTC (EMA50={ema50_touch:.6f}) = zona de break even"
            await set_break_even_stop_short(exchange, position, detalle_toque=detalle)
        else:
            log.info(
                "%s aún no ha tocado la EMA50(1h) después de abrir la posición [EMA50 actual=%.6f]",
                symbol, float(ema50_series.iloc[-1]),
            )

    except Exception as exc:
        log.error("Error procesando TP / stop de break even de %s: %s", symbol, exc)


async def run_paso1_gestion_tp(exchange: "ccxt.bingx", allowed_symbols: set[str], run_gestion_externa: bool = True,
                               market_exchange: "ccxt.bingx | None" = None) -> None:
    open_positions = await get_open_positions(exchange, allowed_symbols, side="short")
    if not open_positions:
        log.info("[Paso 1][SHORT] No hay posiciones SHORT abiertas en pares de futuros USDT.")
        return
    await asyncio.gather(*[
        process_position_tp(exchange, pos, run_gestion_externa, market_exchange) for pos in open_positions
    ])


# ----------------------------------------------------------------------
# PASO 1 (LONG): seguimiento de la entrada, Take Profit y stop de break even
# ----------------------------------------------------------------------
async def _emas_1h(market_exchange: "ccxt.bingx", symbol: str):
    """(EMA50(1h), EMA200(1h)) de la última vela cerrada, o None si faltan velas. Velas PAGINADAS."""
    ohlcv = await strat_short._fetch_ohlcv_paginated(market_exchange, symbol, TIMEFRAME_TP, OHLCV_FETCH_LIMIT_TP)
    closed = ohlcv[:-1]
    if len(closed) < MIN_CANDLES_TP:
        log.warning("%s: datos insuficientes de 1h (%d velas) para EMA50/EMA200 del LONG.", symbol, len(closed))
        return None
    close_series = pd.Series([c[4] for c in closed], dtype="float64")
    return float(ema(close_series, EMA_FAST).iloc[-1]), float(ema(close_series, EMA_SLOW).iloc[-1])


async def _orden_vigente(exchange: "ccxt.bingx", symbol: str, order_id) -> bool:
    """False solo si se confirma que la orden quedó cancelada/expirada/rechazada."""
    try:
        orden = await exchange.fetch_order(str(order_id), symbol)
    except Exception:
        return True
    return str(orden.get("status") or "").lower() not in CLOSED_ORDER_STATES


async def _cancelar_cierres_long(exchange: "ccxt.bingx", symbol: str) -> None:
    """Cancela las órdenes de cierre (venta, lado LONG) que hayan quedado huérfanas."""
    try:
        open_orders = await exchange.fetch_open_orders(symbol)
    except Exception as exc:
        log.warning("%s: no se pudieron leer las órdenes para limpiar cierres del LONG (%s).", symbol, exc)
        return
    for order in open_orders:
        info = order.get("info", {}) or {}
        o_position_side = str(info.get("positionSide") or order.get("positionSide") or "").upper()
        o_side = str(order.get("side") or info.get("side") or "").upper()
        if o_position_side == "LONG" and o_side == "SELL":
            try:
                await exchange.cancel_order(order["id"], symbol)
                log.info("%s: orden de cierre LONG huérfana cancelada (id=%s).", symbol, order["id"])
            except Exception as exc:
                log.warning("%s: no se pudo cancelar la orden de cierre LONG %s: %s", symbol, order.get("id"), exc)


async def _long_revisar_pendiente(exchange: "ccxt.bingx", market_exchange: "ccxt.bingx", rec: dict, demo: bool):
    """
    Revisa una orden límite LONG aún no llenada. Devuelve el registro actualizado
    (llena o todavía pendiente) o None si se canceló/borró.
    """
    symbol = rec["symbol"]
    order_id = rec["order_id"]
    try:
        order = await exchange.fetch_order(str(order_id), symbol)
    except Exception as exc:
        log.warning("%s [LONG]: no se pudo consultar la orden límite %s (%s); se reintenta.", symbol, order_id, exc)
        return rec

    estado = str(order.get("status") or "").lower()

    if estado == "closed":
        entry = order.get("average") or order.get("price") or rec.get("entry_price")
        rec["status"] = "filled"
        rec["entry_price"] = float(entry)
        rec["filled_ts"] = int(order.get("lastTradeTimestamp") or order.get("timestamp") or exchange.milliseconds())
        _track_upsert(LONG_TP_FILE, rec)
        log.info("%s [LONG]: la orden límite se llenó (entrada=%.8f). Pasa a gestión de TP / stop de break even.", symbol, rec["entry_price"])
        return rec

    if estado in CLOSED_ORDER_STATES:
        _track_delete(LONG_TP_FILE, symbol, demo)
        log.info("%s [LONG]: la orden límite %s quedó '%s'; se borra el seguimiento.", symbol, order_id, estado)
        return None

    now_ms = int(exchange.milliseconds())
    since = max(int(rec.get("created_ts") or now_ms), now_ms - 999 * 5 * 60_000)
    try:
        ohlcv = await market_exchange.fetch_ohlcv(symbol, timeframe="5m", since=since, limit=1000)
    except Exception as exc:
        log.warning("%s [LONG]: no se pudieron leer las velas 5m para revisar el máximo (%s).", symbol, exc)
        return rec

    max_seen = max((float(c[2]) for c in ohlcv), default=0.0)
    max_ref = float(rec["max_high_5m"])
    if max_seen > max_ref:
        try:
            await exchange.cancel_order(str(order_id), symbol)
        except Exception as exc:
            log.error("%s [LONG]: el precio rompió el máximo (%.8f > %.8f) pero no se pudo cancelar la orden %s: %s",
                      symbol, max_seen, max_ref, order_id, exc)
            return rec
        _track_delete(LONG_TP_FILE, symbol, demo)
        log.info(
            "Orden límite LONG cancelada: %s | el precio rompió el máximo (%.8f > %.8f) sin tocar la SMA20(5m) | orden_id=%s",
            symbol, max_seen, max_ref, order_id,
        )
        return None

    log.info("%s [LONG]: orden límite pendiente (máximo visto=%.8f <= máximo de referencia=%.8f).", symbol, max_seen, max_ref)
    return rec


async def _long_gestionar_abierta(exchange: "ccxt.bingx", market_exchange: "ccxt.bingx", rec: dict,
                                  position: dict | None, demo: bool, run_gestion_externa: bool) -> None:
    symbol = rec["symbol"]

    if position is None:
        await _cancelar_cierres_long(exchange, symbol)
        _track_delete(LONG_TP_FILE, symbol, demo)
        _track_delete(LONG_SL_FILE, symbol, demo)
        log.info("%s [LONG]: la posición ya no está abierta; se limpiaron los registros de seguimiento.", symbol)
        return

    entry = float(position.get("entryPrice") or rec.get("entry_price") or 0)
    amount = abs(float(position.get("contracts") or 0))
    if entry <= 0 or amount <= 0:
        log.warning("%s [LONG]: entrada/cantidad inválidas, se omite la gestión.", symbol)
        return
    rec["entry_price"] = entry

    sl_rec = _track_find(LONG_SL_FILE, symbol, demo) or {
        "symbol": symbol, "demo": demo, "entry_price": entry, "status": "watching",
        "threshold_pct": None, "trigger_price": None, "be_order_id": None,
        "since_ts": rec.get("filled_ts") or rec.get("created_ts"),
    }
    sl_rec["entry_price"] = entry

    # TP adjunto a la entrada: se verifica que realmente exista; si no, se recrea.
    if rec.get("tp_order_id") == "adjunto":
        existe_tp = await _symbol_has_open_order(exchange, symbol, "TAKE_PROFIT", "LONG", close_side="SELL")
        if existe_tp is False:
            log.info("%s [LONG]: no se ve el Take Profit adjunto en las órdenes abiertas; se recreará.", symbol)
            rec["tp_order_id"] = None
    elif rec.get("tp_order_id") and not await _orden_vigente(exchange, symbol, rec["tp_order_id"]):
        log.info("%s [LONG]: el Take Profit registrado (%s) ya no está vigente; se recreará.", symbol, rec["tp_order_id"])
        rec["tp_order_id"] = None

    # Stop de break even ya colocado que dejó de estar vigente: se vuelve a vigilar la zona.
    if sl_rec.get("be_order_id") and sl_rec.get("status") == "placed" \
            and not await _orden_vigente(exchange, symbol, sl_rec["be_order_id"]):
        log.info("%s [LONG]: el stop de break even (%s) ya no está vigente; se vuelve a vigilar la zona de break even.",
                 symbol, sl_rec["be_order_id"])
        sl_rec["be_order_id"] = None
        sl_rec["status"] = "watching"

    needs_tp = not rec.get("tp_order_id")
    needs_threshold = sl_rec.get("threshold_pct") is None

    if needs_tp or needs_threshold:
        emas = await _emas_1h(market_exchange, symbol)
        if emas is not None:
            ema50, ema200 = emas

            if needs_tp:
                dist_tp = (entry - ema200) / entry * 100
                if dist_tp <= 0:
                    log.warning("%s [LONG]: la EMA200(1h)=%.8f está sobre la entrada=%.8f; TP no calculable (se reintenta).",
                                symbol, ema200, entry)
                else:
                    tp_price = _px(exchange, symbol, entry * (1 + dist_tp / 100))
                    existe = await _symbol_has_open_order(exchange, symbol, "TAKE_PROFIT", "LONG", close_side="SELL")
                    if existe is True:
                        rec["tp_order_id"] = rec.get("tp_order_id") or "existente"
                        log.info("%s [LONG]: ya existe un Take Profit abierto; se omite (evita duplicados).", symbol)
                    elif existe is False:
                        try:
                            # TP LÍMITE (TAKE_PROFIT con precio = gatillo): sin slippage.
                            tp_order = await exchange.create_order(
                                symbol, "TAKE_PROFIT", "sell", amount, tp_price,
                                {"stopPrice": tp_price, "positionSide": "LONG", "workingType": "CONTRACT_PRICE"},
                            )
                            rec["tp_order_id"] = str(tp_order.get("id"))
                            rec["tp_price"] = tp_price
                            rec["tp_distance_pct"] = dist_tp
                            log.info(
                                "Take Profit colocado (LONG): %s | entrada=%.8f | distancia a EMA200(1h)=%.3f%% | TP=%.8f (LÍMITE, sin slippage) | orden_id=%s",
                                symbol, entry, dist_tp, tp_price, rec["tp_order_id"],
                            )
                        except Exception as exc:
                            log.error("Error colocando Take Profit LONG LÍMITE para %s: %s", symbol, exc)

            if needs_threshold:
                dist_be = (entry - ema50) / entry * 100
                if dist_be <= 0:
                    log.warning("%s [LONG]: la EMA50(1h)=%.8f está sobre la entrada=%.8f; umbral de la zona de break even no calculable (se reintenta).",
                                symbol, ema50, entry)
                else:
                    sl_rec["threshold_pct"] = dist_be
                    sl_rec["trigger_price"] = _px(exchange, symbol, entry * (1 + dist_be / 100))
                    log.info("%s [LONG]: la zona de break even se alcanzará al subir %.3f%% desde la entrada (precio gatillo=%.8f).",
                             symbol, dist_be, sl_rec["trigger_price"])

    # ---- Zona de break even (LONG): se coloca el Stop Loss en el precio de entrada ----
    if sl_rec.get("status") == "watching" and sl_rec.get("threshold_pct") is not None:
        if not run_gestion_externa:
            log.info("%s [LONG]: chequeo de la zona de break even omitido (RUN_GESTION_EXTERNA=false en esta corrida).", symbol)
        else:
            try:
                since = int(sl_rec.get("since_ts") or rec.get("filled_ts") or rec.get("created_ts") or 0)
                # Solo velas 1h COMPLETAS posteriores a la entrada: la vela donde se entró incluye
                # precios anteriores a la entrada y su máximo podría disparar el stop antes de tiempo.
                since = (since // 3_600_000 + 1) * 3_600_000
                ohlcv = await market_exchange.fetch_ohlcv(symbol, timeframe="1h", since=since, limit=1000)
                max_high = max((float(c[2]) for c in ohlcv), default=0.0)
                trigger = float(sl_rec["trigger_price"])
                if max_high >= trigger:
                    be_price = _px(exchange, symbol, entry)
                    existe_be = await _symbol_has_open_order(exchange, symbol, "STOP", "LONG", close_side="SELL")
                    if existe_be is True:
                        sl_rec["status"] = "placed"
                        sl_rec["be_order_id"] = sl_rec.get("be_order_id") or "existente"
                        log.info("%s [LONG]: ya existe un Stop Loss de break even abierto; se omite (evita duplicados).", symbol)
                    elif existe_be is False:
                        try:
                            be_order = await exchange.create_order(
                                symbol, "STOP", "sell", amount, be_price,
                                {"stopPrice": be_price, "positionSide": "LONG", "workingType": "CONTRACT_PRICE"},
                            )
                            sl_rec["status"] = "placed"
                            sl_rec["be_order_id"] = str(be_order.get("id"))
                            sl_rec["be_price"] = be_price
                            sl_rec["placed_ts"] = int(exchange.milliseconds())
                            log.info(
                                "Stop Loss break even colocado: %s | LONG | el precio subió %.3f%% desde la entrada "
                                "(gatillo=%.8f, máximo 1h=%.8f) | stop loss=%.8f (precio de entrada) | orden_id=%s | "
                                "ya no cuenta como operación en riesgo",
                                symbol, float(sl_rec["threshold_pct"]), trigger, max_high, be_price, sl_rec["be_order_id"],
                            )
                        except Exception as exc:
                            log.error("Error colocando Stop Loss de break even para %s (LONG): %s", symbol, exc)
                else:
                    log.info("%s [LONG]: aún no llega a la zona de break even (máx 1h=%.8f < %.8f).", symbol, max_high, trigger)
            except Exception as exc:
                log.error("Error evaluando la zona de break even LONG para %s: %s", symbol, exc)

    _track_upsert(LONG_TP_FILE, rec)
    _track_upsert(LONG_SL_FILE, sl_rec)


async def _long_gestionar(exchange: "ccxt.bingx", market_exchange: "ccxt.bingx", rec: dict,
                          position: dict | None, demo: bool, run_gestion_externa: bool) -> None:
    symbol = rec.get("symbol")
    try:
        if rec.get("status") == "pending":
            rec = await _long_revisar_pendiente(exchange, market_exchange, rec, demo)
            if rec is None or rec.get("status") != "filled":
                return
            if position is None:
                try:
                    positions = await get_open_positions(exchange, {symbol}, side="long")
                    position = positions[0] if positions else None
                except Exception as exc:
                    log.warning("%s [LONG]: no se pudo releer la posición (%s); se revisa en la próxima corrida.", symbol, exc)
                    return
        await _long_gestionar_abierta(exchange, market_exchange, rec, position, demo, run_gestion_externa)
    except Exception as exc:
        log.error("Error gestionando el LONG de %s: %s", symbol, exc)


async def run_long_management(exchange: "ccxt.bingx", market_exchange: "ccxt.bingx",
                              allowed_symbols: set[str], run_gestion_externa: bool = True) -> None:
    demo = _es_sandbox(exchange)
    records = [r for r in _load_json_list(LONG_TP_FILE) if bool(r.get("demo")) == demo]
    if not records:
        log.info("[Paso 1][LONG] No hay operaciones LONG en seguimiento.")
        return

    try:
        positions = await get_open_positions(exchange, allowed_symbols, side="long")
    except Exception as exc:
        log.error("[Paso 1][LONG] No se pudieron leer las posiciones LONG: %s", exc)
        return
    by_symbol = {p["symbol"]: p for p in positions}

    log.info("[Paso 1][LONG] Operaciones LONG en seguimiento: %d", len(records))
    await asyncio.gather(*[
        _long_gestionar(exchange, market_exchange, rec, by_symbol.get(rec["symbol"]), demo, run_gestion_externa)
        for rec in records
    ])


# ----------------------------------------------------------------------
# LÍMITE DE OPERACIONES EN RIESGO (SHORT + LONG juntos)
#   En riesgo = operación que NO tiene su stop de break even colocado. Cuentan
#   también las entradas pendientes (STOP-limit SHORT sin activar y límite LONG
#   sin llenar).
# ----------------------------------------------------------------------
async def _short_tiene_be(exchange: "ccxt.bingx", symbol: str):
    """
    True si el SHORT ya no está en riesgo (stop de break even vigente, o registro de
    riesgo eliminado de la etapa sin stop); False si sigue en riesgo; None si no se pudo verificar.
    """
    demo = _es_sandbox(exchange)
    if _buscar_protector(symbol, "RIESGO_ELIMINADO", demo):
        return True

    abierta = await _symbol_has_open_order(exchange, symbol, "STOP", "SHORT", close_side="BUY")
    if abierta is None:
        return None
    if abierta:
        return True
    registro = _buscar_protector(symbol, "BE", demo)
    if registro:
        return await _orden_vigente(exchange, symbol, registro.get("order_id"))
    return False


async def contar_operaciones_en_riesgo(exchange_short: "ccxt.bingx", exchange_long: "ccxt.bingx",
                                       allowed_symbols: set[str]):
    """
    Devuelve la lista de operaciones en riesgo (textos), o None si no se pudo contar.
    Ante la duda (no se pudo verificar el estado de un SHORT) cuenta la operación como en riesgo.
    """
    try:
        en_riesgo: list[str] = []

        # --- SHORT: posiciones abiertas sin stop de break even ---
        short_positions = await get_open_positions(exchange_short, allowed_symbols, side="short")
        symbols_short = set()
        for pos in short_positions:
            symbol = pos["symbol"]
            symbols_short.add(symbol)
            if await _short_tiene_be(exchange_short, symbol) is not True:
                en_riesgo.append(f"{symbol} SHORT")

        # --- SHORT: entradas STOP-limit pendientes (venta, lado SHORT) ---
        try:
            open_orders = await exchange_short.fetch_open_orders()
            pendientes = set()
            for order in open_orders:
                info = order.get("info", {}) or {}
                o_position_side = str(info.get("positionSide") or order.get("positionSide") or "").upper()
                o_side = str(order.get("side") or info.get("side") or "").upper()
                symbol = order.get("symbol")
                if o_position_side == "SHORT" and o_side == "SELL" and symbol in allowed_symbols and symbol not in symbols_short:
                    pendientes.add(symbol)
            for symbol in sorted(pendientes):
                en_riesgo.append(f"{symbol} SHORT (entrada pendiente)")
        except Exception as exc:
            log.warning(
                "[Límite de riesgo] ADVERTENCIA: no se pudieron leer las órdenes abiertas de la cuenta SHORT "
                "para contar entradas pendientes; se cuentan solo las posiciones abiertas (%s).", exc,
            )

        # --- LONG: posiciones abiertas + entradas pendientes en seguimiento, sin stop de break even ---
        demo_long = _es_sandbox(exchange_long)
        long_positions = await get_open_positions(exchange_long, allowed_symbols, side="long")
        symbols_long = {p["symbol"] for p in long_positions} | _symbols_long_en_seguimiento(demo_long)
        for symbol in sorted(symbols_long):
            sl_rec = _track_find(LONG_SL_FILE, symbol, demo_long)
            if not (sl_rec and sl_rec.get("status") in LONG_ESTADOS_SIN_RIESGO):
                en_riesgo.append(f"{symbol} LONG")

        return en_riesgo
    except Exception as exc:
        log.error("[Límite de riesgo] No se pudo contar las operaciones en riesgo: %s", exc)
        return None


async def simbolos_short_pendientes(exchange_short: "ccxt.bingx", allowed_symbols: set[str]) -> set[str]:
    """
    Símbolos con una orden de ENTRADA SHORT (venta, lado SHORT) todavía abierta, es decir,
    un STOP-limit en la SMA20(5m) que aún no se activó. Se usan para que el escáner NO abra
    otro SHORT sobre el mismo par mientras esa orden siga viva (evita entradas duplicadas).
    Si no se pueden leer las órdenes se devuelve un conjunto vacío y se avisa.
    """
    try:
        open_orders = await exchange_short.fetch_open_orders()
    except Exception as exc:
        log.warning(
            "[Entradas] ADVERTENCIA: no se pudieron obtener las órdenes abiertas de la cuenta SHORT "
            "para excluir pares con entrada pendiente; esta corrida solo excluye los SHORT ya abiertos (%s).", exc,
        )
        return set()

    pendientes: set[str] = set()
    for order in open_orders:
        info = order.get("info", {}) or {}
        o_position_side = str(info.get("positionSide") or order.get("positionSide") or "").upper()
        o_side = str(order.get("side") or info.get("side") or "").upper()
        symbol = order.get("symbol")
        if o_position_side == "SHORT" and o_side == "SELL" and symbol in allowed_symbols:
            pendientes.add(symbol)

    if pendientes:
        log.info("[Entradas] Pares con entrada SHORT pendiente (excluidos del escáner SHORT): %s",
                 ", ".join(sorted(pendientes)))
    return pendientes


# ----------------------------------------------------------------------
# PASOS 14-15: apalancamiento/margen y ejecución de la entrada.
# ----------------------------------------------------------------------
_MAX_POSITION_VALUE_RE = re.compile(
    r"maximum position value for this leverage is\s*([\d.]+)", re.IGNORECASE
)
_NOTIONAL_CAP_SAFETY_FACTOR = 0.995


def _extract_max_position_value(exc: Exception) -> float | None:
    match = _MAX_POSITION_VALUE_RE.search(str(exc))
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


async def _create_order_with_notional_cap_retry(
    exchange: "ccxt.bingx", symbol: str, order_type: str, side: str,
    amount: float, price, params: dict, last_price: float,
) -> dict:
    """Si BingX rechaza la orden por exceder el notional máximo, recalcula `amount` y reintenta UNA vez."""
    try:
        return await exchange.create_order(symbol, order_type, side, amount, price, params)
    except Exception as exc:
        max_notional = _extract_max_position_value(exc)
        if max_notional is None:
            raise

        capped_amount = (max_notional * _NOTIONAL_CAP_SAFETY_FACTOR) / last_price
        if capped_amount <= 0:
            raise

        log.warning(
            "%s: la orden excedía el notional máximo permitido por BingX para este apalancamiento "
            "(límite real=%.2f USDT). Reintentando UNA vez con tamaño reducido: amount=%.8f (antes %.8f)",
            symbol, max_notional, capped_amount, amount,
        )
        return await exchange.create_order(symbol, order_type, side, capped_amount, price, params)


async def _create_entry_order(
    exchange: "ccxt.bingx", symbol: str, order_type: str, side: str,
    amount: float, price, params: dict, last_price: float, tp_price: float | None,
):
    """
    Crea la orden de entrada. Con `tp_price` (solo LONG) lleva el Take Profit
    ADJUNTO. Cadena de intentos:
      1) TP adjunto LÍMITE (sin slippage)  <- preferido  (type = TAKE_PROFIT)
      2) TP adjunto a MERCADO (si BingX no acepta el límite adjunto)
      3) Entrada SIN TP (el Paso 1 lo colocará después)
    Con `tp_price=None` (SHORT) la entrada va directamente SIN TP.
    Devuelve (orden, tp_adjunto: bool).
    """
    if tp_price is not None:
        intentos = (
            # BingX solo acepta type = STOP | TAKE_PROFIT | STOP_MARKET | TAKE_PROFIT_MARKET.
            ("LÍMITE", {"triggerPrice": tp_price, "price": tp_price, "type": "TAKE_PROFIT"}),
            # Se deja EXACTAMENTE como funcionaba antes (sin "type").
            ("MERCADO", {"triggerPrice": tp_price}),
        )
        intentos = _ordenar_por_recordado(intentos, _params_recordado(exchange, "long_tp_adjunto"))
        for nombre, tp_cfg in intentos:
            params_tp = dict(params)
            params_tp["takeProfit"] = tp_cfg
            token = _DIAG_SILENCIADO.set(True)
            try:
                order = await _create_order_with_notional_cap_retry(
                    exchange, symbol, order_type, side, amount, price, params_tp, last_price,
                )
                if nombre == "MERCADO":
                    log.warning(
                        "%s: BingX no aceptó el TP adjunto LÍMITE; la entrada quedó con TP adjunto a MERCADO "
                        "(puede tener slippage en mechonazos).", symbol,
                    )
                else:
                    log.info("%s: Take Profit adjunto LÍMITE aceptado por BingX (TP=%.8f, sin slippage).", symbol, tp_price)
                _params_guardar(exchange, "long_tp_adjunto", nombre)
                return order, True
            except Exception as exc:
                _params_error(exchange, "long_tp_adjunto", nombre, exc)
                log.info("[Params] %s: TP adjunto %s no aceptado (%s).", symbol, nombre, exc)
            finally:
                _DIAG_SILENCIADO.reset(token)
        log.warning("%s: se reintenta la entrada SIN TP (el Paso 1 lo colocará).", symbol)
    order = await _create_order_with_notional_cap_retry(
        exchange, symbol, order_type, side, amount, price, params, last_price,
    )
    return order, False


async def _entrada_short_stop(exchange: "ccxt.bingx", symbol: str, amount: float,
                              ma20: float, last_price: float) -> dict:
    """
    Entrada SHORT pendiente (se activa al subir hasta la SMA20(5m)).
    Prueba variantes en cadena (la recordada en json/entry_params.json va primero) y se
    queda con la primera que BingX acepte. Cada error se anota en el JSON y, si el mensaje
    de BingX nombra un tipo de orden aún no probado, se prueba también.
    Durante el aprendizaje NO se avisa por Telegram; si todas fallan, sí.
    """
    try:
        from ccxt.base.errors import NetworkError
    except Exception:  # pragma: no cover
        NetworkError = ()

    lado = {"positionSide": "SHORT"}
    cola = _ordenar_por_recordado((
        ("STOP límite (stopPrice)", "STOP", ma20, {"stopPrice": ma20, **lado}),
        ("limit + triggerPrice (ccxt)", "limit", ma20, {"triggerPrice": ma20, **lado}),
        ("TRIGGER_LIMIT", "TRIGGER_LIMIT", ma20,
         {"stopPrice": ma20, "workingType": "CONTRACT_PRICE", **lado}),
        ("TRIGGER_MARKET", "TRIGGER_MARKET", None,
         {"stopPrice": ma20, "workingType": "CONTRACT_PRICE", **lado}),
        ("STOP límite (triggerPrice)", "STOP", ma20, {"triggerPrice": ma20, **lado}),
        ("STOP_MARKET", "STOP_MARKET", None, {"stopPrice": ma20, **lado}),
    ), _params_recordado(exchange, "short_pendiente"))

    tipos_probados: set = set()
    errores: list[str] = []
    ultimo = None
    while cola:
        nombre, tipo, precio, params = cola.pop(0)
        tipos_probados.add(str(tipo).upper())
        token = _DIAG_SILENCIADO.set(True)
        try:
            order = await _create_order_with_notional_cap_retry(
                exchange, symbol, tipo, "sell", amount, precio, params, last_price,
            )
            _params_guardar(exchange, "short_pendiente", nombre)
            return order
        except Exception as exc:
            # Un error de red es ambiguo (la orden pudo llegar): NO se reintenta para no duplicar.
            if NetworkError and isinstance(exc, NetworkError):
                raise
            ultimo = exc
            _params_error(exchange, "short_pendiente", nombre, exc)
            errores.append(f"{nombre}: {str(exc)[:160]}")
            log.info("[Params] %s SHORT: variante '%s' no aceptada (%s).", symbol, nombre, str(exc)[:160])
            pista = _pista_tipo_en_error(exc, tipos_probados)
            if pista:
                pista_precio = None if pista.endswith("_MARKET") else ma20
                cola.insert(0, (f"pista_{pista}", pista, pista_precio, {"stopPrice": ma20, **lado}))
                log.info("[Params] %s SHORT: el error de BingX nombra el tipo %s; se prueba.", symbol, pista)
        finally:
            _DIAG_SILENCIADO.reset(token)

    log.error("%s [SHORT]: BingX no aceptó NINGUNA variante de la entrada pendiente. Errores: %s",
              symbol, " || ".join(errores))
    raise ultimo


def _calcular_tp_entrada(exchange: "ccxt.bingx", symbol: str, direccion: str,
                         entry_ref: float, ema200_1h) -> float | None:
    """
    SHORT: TP = EMA200(1h) (debe quedar bajo la entrada). (Ya no se usa: el SHORT entra sin TP adjunto.)
    LONG : TP = entrada + distancia entrada->EMA200(1h) (la EMA200(1h) debe quedar bajo la entrada).
    """
    if ema200_1h is None or entry_ref <= 0:
        return None
    ema200_1h = float(ema200_1h)
    if ema200_1h >= entry_ref:
        log.warning(
            "%s [TP adjunto][%s]: la EMA200(1h)=%.8f está sobre la entrada=%.8f; TP no calculable, "
            "la entrada va sin TP (el Paso 1 lo reintenta).", symbol, direccion.upper(), ema200_1h, entry_ref,
        )
        return None
    if direccion == "short":
        return _px(exchange, symbol, ema200_1h)
    return _px(exchange, symbol, 2 * entry_ref - ema200_1h)


_MAX_LEVERAGE_RE_PATTERNS = (
    re.compile(r"maximum leverage (?:is|allowed is)\s*([\d.]+)", re.IGNORECASE),
    re.compile(r"leverage[^\d]{0,40}([\d]{1,4})\s*x?\b[^.]{0,40}(?:max|maximum)", re.IGNORECASE),
    re.compile(r"(?:max|maximum)[^\d]{0,20}leverage[^\d]{0,20}([\d]{1,4})", re.IGNORECASE),
)


def _extract_max_leverage(exc: Exception) -> int | None:
    text = str(exc)
    for pattern in _MAX_LEVERAGE_RE_PATTERNS:
        match = pattern.search(text)
        if match:
            try:
                value = int(float(match.group(1)))
                if value > 0:
                    return value
            except ValueError:
                continue
    return None


async def _set_leverage_with_cap_retry(exchange: "ccxt.bingx", symbol: str, leverage: int, side: str = "SHORT") -> int | None:
    """Configura el apalancamiento. Si BingX lo rechaza por exceder el máximo del par, reintenta UNA vez con el máximo real."""
    try:
        await exchange.set_leverage(leverage, symbol, params={"side": side})
        return leverage
    except Exception as exc:
        max_leverage = _extract_max_leverage(exc)
        if max_leverage is None:
            log.error(
                "%s: BingX rechazó el apalancamiento %dx (%s) y no se pudo interpretar el límite real "
                "del mensaje de error (guárdalo para ajustar el parser): %s",
                symbol, leverage, side, exc,
            )
            return None

        log.warning(
            "%s: BingX rechazó %dx (%s) por exceder el máximo real del par. Reintentando con el máximo real: %dx",
            symbol, leverage, side, max_leverage,
        )
        try:
            await exchange.set_leverage(max_leverage, symbol, params={"side": side})
            return max_leverage
        except Exception as exc2:
            log.error("%s: también falló al configurar el apalancamiento máximo real (%dx, %s): %s", symbol, max_leverage, side, exc2)
            return None


def _nota_entrada(plan: dict) -> str:
    """
    Texto informativo para el log de entrada (y por tanto para Telegram).
    Primero las lecturas del momento (RSI6 15m y 5m y pérdida de volatilidad); en los
    patrones con ambas medias sobre la EMA200 en 4h después el MACRO ANÁLISIS: RSI6 de
    la vela 4h anterior ya cerrada. Si es GRAN SLAM, se indica el mínimo 4h del TP.
    """
    def f(v):
        return "n/d" if v is None else f"{v:.1f}"

    tf_sing = "15m" if plan.get("singularidad_15m") else "5m"
    nota = (
        f"patrón 4h={plan.get('patron_4h')} | singularidad en {tf_sing} | "
        f"RSI6 15m={f(plan.get('rsi6_15m'))}, 5m={f(plan.get('rsi6_5m'))} | "
        f"pérdida de volatilidad={'SÍ' if plan.get('perdida_volatilidad') else 'no'}"
    )
    if plan.get("macro_aplica"):
        nota += f" | Macro análisis (vela 4h anterior, cerrada): RSI6={f(plan.get('rsi6_4h_macro'))}"
    if plan.get("gran_slam"):
        nota += f" | GRAN SLAM: TP al mínimo 4h={plan.get('min_4h_gran_slam'):.8f}"
    if plan.get("dir_nota"):
        nota += f" | {plan['dir_nota']}"
    if plan.get("margen_nota"):
        nota += f" | {plan['margen_nota']}"
    return nota


# ----------------------------------------------------------------------
# GESTIÓN DE RIESGO (TODAS las entradas, SHORT y LONG):
#   BINGX_LOW_RISK=true  -> 5% del MARGEN LIBRE
#   BINGX_LOW_RISK=false -> 10% del MARGEN LIBRE
# ----------------------------------------------------------------------
def _fraccion_margen() -> tuple[float, str]:
    if strat_short.LOW_RISK:
        return strat_short.MARGIN_PCT_REDUCED, f"{strat_short.MARGIN_PCT_REDUCED * 100:.0f}% del margen libre (BINGX_LOW_RISK=true)"
    return strat_short.MARGIN_PCT_OF_ACCOUNT, f"{strat_short.MARGIN_PCT_OF_ACCOUNT * 100:.0f}% del margen libre (BINGX_LOW_RISK=false)"


def _registrar_entrada_long(exchange: "ccxt.bingx", plan: dict, order: dict, touched: bool,
                            last_price: float, leverage: int, amount: float,
                            tp_price: float | None, tp_adjunto: bool) -> None:
    """Anota la entrada LONG en json/long_take_profit_tracking.json para darle seguimiento."""
    now_ms = int(exchange.milliseconds())
    if touched:
        entry_price = float(order.get("average") or last_price)
    else:
        entry_price = float(plan["ma20_5m_value"])

    rec = {
        "symbol": plan["symbol"],
        "demo": _es_sandbox(exchange),
        "status": "filled" if touched else "pending",
        "entry_type": "market" if touched else "limit",
        "order_id": str(order.get("id")),
        "entry_price": entry_price,
        "max_high_5m": float(plan["max_high_5m"]),
        "leverage": leverage,
        "amount": float(order.get("amount") or amount),
        "created_ts": now_ms,
        "filled_ts": now_ms if touched else None,
        "tp_price": tp_price if tp_adjunto else None,
        "tp_distance_pct": None,
        "tp_order_id": "adjunto" if tp_adjunto else None,
    }
    _track_upsert(LONG_TP_FILE, rec)


async def execute_entry(exchange: "ccxt.bingx", plan: dict) -> bool:
    """
    Paso 14 (apalancamiento y margen) + Paso 15 (ejecución), SHORT o LONG
    según plan["direccion"]. Devuelve True si la orden de entrada quedó colocada.
      SHORT: SIN TP adjunto. precio <= SMA20(5m) -> mercado; si no, STOP-limit en la SMA20(5m).
             El Take Profit lo coloca el Paso 1 (cron externo) al tocar la SMA20(1h)
             (GRAN SLAM: apuntando al mínimo 4h, que se guarda en json/protective_orders.json).
      LONG : ORDEN LÍMITE en la SMA20(5m), con Take Profit ADJUNTO (límite).
             Apalancamiento: distancia del precio de entrada a la EMA200(5m).
             (Si el precio ya está bajo la SMA20(5m), la límite se llena al momento y
             el precio de entrada de referencia es el precio actual.)
    Margen (todas las entradas): BINGX_LOW_RISK (5% / 10% del margen LIBRE).
    """
    symbol = plan["symbol"]
    direccion = plan.get("direccion", "short")
    es_long = direccion == "long"
    tag = direccion.upper()
    max_high_5m = plan["max_high_5m"]
    ma20_5m_value = plan["ma20_5m_value"]
    es_maximo_round = plan.get("es_maximo_round", True)

    market = exchange.markets.get(symbol, {})
    if _looks_like_forex_or_cfd(market):
        log.error(
            "%s: BLOQUEADO -- parece ser forex/CFD/índice/acción sintética, no un futuro perpetuo cripto. "
            "No se ejecuta la entrada.",
            symbol,
        )
        return False

    if not es_maximo_round:
        log.warning("[Entrada descartada] %s %s: es_maximo_round=False, no se opera nada.", symbol, tag)
        return False

    try:
        ticker = await exchange.fetch_ticker(symbol)
        last_price = ticker.get("last")
        if last_price is None:
            log.error("%s: no se pudo obtener el precio actual, se omite la entrada.", symbol)
            return False
        last_price = float(last_price)

        touched = False
        if es_long:
            # Orden límite en la SMA20(5m); si el precio ya está debajo, entra al precio actual.
            limite = _px(exchange, symbol, ma20_5m_value)
            reference_price = min(last_price, limite)
            log.info(
                "%s [Paso 14][LONG] Entrada LÍMITE en la SMA20(5m)=%.8f -> distancia usa %.8f",
                symbol, limite, reference_price,
            )
        else:
            touched = last_price <= ma20_5m_value
            if touched:
                reference_price = last_price
                log.info(
                    "%s [Paso 14][%s] Entrada será a MERCADO -> distancia usa el precio actual=%.8f (no la SMA20)",
                    symbol, tag, reference_price,
                )
            else:
                reference_price = ma20_5m_value
                log.info(
                    "%s [Paso 14][%s] Entrada será STOP -> distancia usa la SMA20(5m)=%.8f",
                    symbol, tag, reference_price,
                )

        try:
            if es_long:
                ema_lev = plan["ema200_5m_value"]
                log.info("%s [Paso 14][LONG] Apalancamiento: distancia a la EMA200(5m)=%.8f", symbol, ema_lev)
                leverage_calc = strat_short.calculate_leverage_long(reference_price, ema_lev)
            else:
                leverage_calc = strat_short.calculate_leverage(max_high_5m, reference_price)
        except ValueError as exc:
            log.warning("[Entrada descartada] %s %s en [Paso 14]: %s", symbol, tag, exc)
            return False

        max_leverage_exchange = await strat_short.get_max_leverage_for_symbol(exchange, symbol)
        if max_leverage_exchange is not None:
            leverage_wanted = min(int(leverage_calc), max_leverage_exchange)
        else:
            leverage_wanted = int(leverage_calc)
            log.warning(
                "%s: no se pudo confirmar el apalancamiento máximo real del exchange; "
                "se usará el calculado (%dx) sin capar -- BingX lo validará al ejecutar la entrada.",
                symbol, leverage_wanted,
            )

        await exchange.set_margin_mode("isolated", symbol)

        leverage = await _set_leverage_with_cap_retry(exchange, symbol, leverage_wanted, side=tag)
        if leverage is None:
            log.error("%s: no se pudo configurar el apalancamiento en BingX, se omite la entrada.", symbol)
            return False

        # Margen: BINGX_LOW_RISK (5% / 10% del margen LIBRE) para TODAS las entradas.
        margin_fraction, margen_motivo = _fraccion_margen()
        plan["margen_nota"] = f"margen {margen_motivo}"
        margin_usdt = await strat_short.calculate_position_size(exchange, symbol, leverage, margin_fraction)

        if margin_usdt <= 0:
            log.warning("[Entrada descartada] %s %s en [Paso 14]: margen calculado <= 0", symbol, tag)
            return False

        log.info(
            "%s aprobó [Paso 14][%s]: apalancamiento=%dx (calculado=%.1fx, máx. exchange=%s) | margen=%.2f USDT",
            symbol, tag, leverage, leverage_calc,
            f"{max_leverage_exchange}x" if max_leverage_exchange is not None else "desconocido",
            margin_usdt,
        )

        notional = margin_usdt * leverage

        if es_long:
            amount = notional / limite
            # Take Profit adjunto (solo LONG), calculado desde el precio de entrada.
            tp_price = _calcular_tp_entrada(exchange, symbol, direccion, reference_price, plan.get("ema200_1h_value"))

            order, tp_adj = await _create_entry_order(
                exchange, symbol, "limit", "buy", amount, limite,
                {"positionSide": "LONG"}, limite, tp_price,
            )
            log.info(
                "[Paso 15][LONG] LIMIT order placed at MA20(5m)=%.8f: %s | margin=%.2f USDT | leverage=%dx | order_id=%s | TP adjunto=%s | %s",
                limite, symbol, margin_usdt, leverage, order.get("id"), tp_price if tp_adj else "no", _nota_entrada(plan),
            )
            _registrar_entrada_long(exchange, plan, order, False, last_price, leverage, amount, tp_price, tp_adj)
            return True
        else:
            amount = notional / last_price
            # SHORT: siempre SIN TP adjunto. El Paso 1 coloca el TP.
            if touched:
                order, _tp_adj = await _create_entry_order(
                    exchange, symbol, "market", "sell", amount, None,
                    {"positionSide": "SHORT"}, last_price, None,
                )
                log.info(
                    "[Paso 15][SHORT] Market entry executed: %s | margin=%.2f USDT | leverage=%dx | order_id=%s | TP adjunto=no | %s",
                    symbol, margin_usdt, leverage, order.get("id"), _nota_entrada(plan),
                )
            else:
                # Entrada pendiente: _entrada_short_stop prueba variantes si BingX responde 109420.
                order = await _entrada_short_stop(exchange, symbol, amount, ma20_5m_value, last_price)
                log.info(
                    "[Paso 15][SHORT] Short STOP-LIMIT order placed at MA20(5m)=%.6f: %s | margin=%.2f USDT | leverage=%dx | order_id=%s | TP adjunto=no | %s",
                    ma20_5m_value, symbol, margin_usdt, leverage, order.get("id"), _nota_entrada(plan),
                )

            # GRAN SLAM: se guarda el mínimo 4h para que el Paso 1 apunte el TP ahí.
            demo_short = _es_sandbox(exchange)
            if plan.get("gran_slam") and plan.get("min_4h_gran_slam"):
                _registrar_protector(
                    exchange, symbol, "GRAN_SLAM", order.get("id"),
                    {"min_4h": float(plan["min_4h_gran_slam"])},
                )
                log.info(
                    "[GRAN SLAM] %s SHORT registrado: el Take Profit irá al mínimo 4h=%.8f (se coloca al tocar la SMA20(1h)).",
                    symbol, float(plan["min_4h_gran_slam"]),
                )
            else:
                # Evita que un registro viejo de otra operación del mismo par altere este TP.
                _borrar_protector(symbol, "GRAN_SLAM", demo_short)
            return True

    except Exception as exc:
        log.error("Error ejecutando entrada %s para %s: %s", tag, symbol, exc)
        return False


# ----------------------------------------------------------------------
# PASOS 2-15: escáner de entradas
# ----------------------------------------------------------------------
async def _scan_and_collect_plans(market_exchange: "ccxt.bingx", allowed_symbols: set[str],
                                  excl_short: set[str], excl_long: set[str]) -> list[dict]:
    candidatos = [s for s in allowed_symbols if not (s in excl_short and s in excl_long)]
    log.info("[Pasos 2-15] Escaneando %d pares candidatos para nuevas entradas...", len(candidatos))

    # Escáner completo: reintentos por par y rondas de repaso (ver utils/resilience.py).
    results = await resilience.scan_all(strat_short.evaluate_symbol, market_exchange, candidatos)

    plans = []
    for plan, _fs in results:
        if plan is None:
            continue
        excluido = excl_long if plan.get("direccion") == "long" else excl_short
        if plan["symbol"] in excluido:
            log.warning("[Entrada descartada] %s %s: señal ignorada, ya hay una operación de ese lado abierta o en seguimiento.",
                        plan["symbol"], plan.get("direccion", "short").upper())
            continue
        plans.append(plan)

    rejection_counts: dict = {}
    for _plan, failed_step in results:
        if failed_step is not None:
            rejection_counts[failed_step] = rejection_counts.get(failed_step, 0) + 1

    if rejection_counts:
        resumen = ", ".join(
            f"Paso {paso}: {count}"
            for paso, count in sorted(rejection_counts.items(), key=lambda x: str(x[0]))
        )
        log.info("[Pasos 2-15] Resumen de descartes por paso -> %s", resumen)

    log.info("[Pasos 2-15] Pares que cumplen TODAS las condiciones: %d", len(plans))
    return plans


async def run_pasos_2_a_15_entradas(
    exchange_short: "ccxt.bingx",
    exchange_long: "ccxt.bingx",
    market_exchange: "ccxt.bingx",
    allowed_symbols: set[str],
    excl_short: set[str],
    excl_long: set[str],
) -> None:
    """
    Escanea los pares permitidos y abre SHORT (en `exchange_short`) o LONG (en `exchange_long`),
    respetando el máximo de MAX_OPERACIONES_EN_RIESGO operaciones en riesgo (sin stop de break even).
    Las señales se ejecutan en el orden en que salen del escáner.
    """
    plans = await _scan_and_collect_plans(market_exchange, allowed_symbols, excl_short, excl_long)
    for plan in plans:
        log.info(
            "  -> %s %s | patrón 4h=%s | máximo(5m)=%.8f | SMA20(5m)=%.8f | EMA200(5m)=%.8f | es_maximo_round=%s | gran_slam=%s",
            plan.get("direccion", "short").upper(), plan["symbol"], plan.get("patron_4h"),
            plan["max_high_5m"], plan["ma20_5m_value"], plan.get("ema200_5m_value", float("nan")),
            plan.get("es_maximo_round"), plan.get("gran_slam"),
        )

    if not plans:
        return

    base_inicial = None   # operaciones en riesgo al empezar a abrir
    colocadas = 0         # entradas colocadas en esta corrida
    for idx, plan in enumerate(plans):
        # Se revalida ANTES de cada entrada para que dos señales seguidas no se pasen del límite.
        en_riesgo = await contar_operaciones_en_riesgo(exchange_short, exchange_long, allowed_symbols)
        if en_riesgo is None:
            log.error(
                "[Límite de riesgo] No se pudo verificar cuántas operaciones hay en riesgo; "
                "NO se abre ninguna entrada en esta corrida (%d señal(es) pendientes).", len(plans) - idx,
            )
            return
        if base_inicial is None:
            base_inicial = len(en_riesgo)
        total = max(len(en_riesgo), base_inicial + colocadas)

        if total >= MAX_OPERACIONES_EN_RIESGO:
            omitidas = [f"{p['symbol']} {p.get('direccion', 'short').upper()}" for p in plans[idx:]]
            log.warning(
                "[Límite de riesgo] BLOQUEADA: ya hay %d/%d operaciones en riesgo (%s). "
                "Se omiten %d señal(es): %s",
                total, MAX_OPERACIONES_EN_RIESGO, ", ".join(en_riesgo) or "n/d", len(omitidas), ", ".join(omitidas),
            )
            return

        log.info("[Límite de riesgo] %d/%d operaciones en riesgo (%s). Cupo disponible: %d.",
                 total, MAX_OPERACIONES_EN_RIESGO, ", ".join(en_riesgo) or "ninguna",
                 MAX_OPERACIONES_EN_RIESGO - total)

        ex = exchange_long if plan.get("direccion") == "long" else exchange_short
        if await execute_entry(ex, plan):
            colocadas += 1


async def ensure_hedge_mode(exchange: "ccxt.bingx", label: str) -> None:
    """Todo el bot asume HEDGE MODE (positionSide LONG/SHORT independientes)."""
    try:
        await exchange.set_position_mode(True)
        log.info("[%s] Modo de posición configurado en HEDGE (dual side) correctamente.", label)
    except Exception as exc:
        log.warning(
            "[%s] No se pudo confirmar/forzar el Hedge Mode (puede que ya esté activado, "
            "o que ya existan posiciones abiertas que impiden cambiarlo): %s", label, exc,
        )


# ----------------------------------------------------------------------
# Orquestación general
# (El barrido de balance ya NO está aquí: vive en utils/notify_closed.py)
# ----------------------------------------------------------------------
def _get_bot_mode() -> str:
    mode = os.environ.get("BOT_MODE", "full").strip().lower()
    if mode not in ("full", "tp_only"):
        log.warning("BOT_MODE='%s' no reconocido, se usa 'full' por defecto.", mode)
        return "full"
    return mode


async def main() -> None:
    demo_short = _env_flag("BINGX_DEMO_SHORT", "false")
    demo_long = _env_flag("BINGX_DEMO_LONG", "false")

    exchange_short = build_exchange(demo_short, "SHORT")
    if demo_long == demo_short:
        exchange_long = exchange_short
        log.info("[LONG] Mismo modo que SHORT (demo=%s): se reutiliza la conexión de cuenta.", demo_long)
    else:
        exchange_long = build_exchange(demo_long, "LONG")

    market_exchange = build_market_data_exchange([(exchange_short, demo_short), (exchange_long, demo_long)])

    # Reintentos en lecturas (100410) + diagnóstico en escrituras (ver utils/resilience.py).
    resilience.instrument(market_exchange, [exchange_short, exchange_long])

    cuentas_unicas = [(exchange_short, "SHORT")]
    if exchange_long is not exchange_short:
        cuentas_unicas.append((exchange_long, "LONG"))
    else:
        cuentas_unicas = [(exchange_short, "SHORT/LONG")]

    mode = _get_bot_mode()
    run_gestion_externa = _env_flag("RUN_GESTION_EXTERNA", "false")
    log.info("Modo de ejecución: %s", mode)
    log.info(
        "BINGX_LOW_RISK=%s (margen %s del MARGEN LIBRE para todas las entradas) | máximo de operaciones en riesgo: %d",
        strat_short.LOW_RISK, "5%" if strat_short.LOW_RISK else "10%", MAX_OPERACIONES_EN_RIESGO,
    )
    log.info(
        "Gestión de posiciones desde el disparador externo (SHORT: TP al tocar la SMA20(1h) y Stop Loss de break "
        "even al tocar la EMA50(1h), solo tras la apertura | LONG: Stop Loss de break even al subir la distancia "
        "a la EMA50(1h)) %s en esta corrida (RUN_GESTION_EXTERNA=%s).",
        "ACTIVADA" if run_gestion_externa else "DESACTIVADA",
        run_gestion_externa,
    )

    try:
        for ex, _label in cuentas_unicas:
            await ex.load_markets()
            await ensure_hedge_mode(ex, _label)

        ensure_json_files()

        allowed_symbols = set(await get_usdt_futures_symbols(market_exchange))

        short_positions = await get_open_positions(exchange_short, allowed_symbols, side="short")
        # Solo posiciones abiertas: es lo que usa la limpieza de registros protectores.
        symbols_short_abiertos = {p["symbol"] for p in short_positions}
        await limpiar_protectores_sin_posicion(exchange_short, symbols_short_abiertos)

        long_positions = await get_open_positions(exchange_long, allowed_symbols, side="long")

        # La gestión de posiciones (TP / stop de break even / cancelaciones) va SIEMPRE primero:
        # el conteo de operaciones en riesgo del escáner debe ver el estado ya actualizado.
        await asyncio.gather(
            run_paso1_gestion_tp(exchange_short, allowed_symbols, run_gestion_externa, market_exchange),
            run_long_management(exchange_long, market_exchange, allowed_symbols, run_gestion_externa),
        )

        if mode != "tp_only":
            # Exclusión SHORT del escáner = posiciones SHORT abiertas + pares con una entrada
            # STOP-limit SHORT todavía pendiente (evita abrir un segundo SHORT sobre el mismo par).
            pendientes_short = await simbolos_short_pendientes(exchange_short, allowed_symbols)
            excl_short = symbols_short_abiertos | pendientes_short

            # Se recalcula tras la gestión (p. ej. una orden límite LONG pudo cancelarse).
            excl_long = {p["symbol"] for p in long_positions} | _symbols_long_en_seguimiento(demo_long)
            await run_pasos_2_a_15_entradas(
                exchange_short, exchange_long, market_exchange, allowed_symbols, excl_short, excl_long,
            )

    finally:
        for ex, _label in cuentas_unicas:
            await ex.close()
        if market_exchange is not exchange_short and market_exchange is not exchange_long:
            await market_exchange.close()


if __name__ == "__main__":
    asyncio.run(main())
