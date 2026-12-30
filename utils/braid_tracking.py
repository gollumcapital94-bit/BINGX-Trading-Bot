"""
Arranque del bot + seguimiento del TRENZADO en L1 -> entrada SHORT.
(Fusion de utils/run_bot.py y utils/braid_tracking.py.)

Se ejecuta desde la raiz del repo:  python -m utils.braid_tracking
Arranca script.py sin modificar su logica ni la de strategy.py.
Estado: json/short_braid_tracking.json

  1) register(plan, demo): guarda el maximo de 1h de la senal.
  2) Espera una vela ROJA de 4h cerrada, posterior a la senal.
     Si el maximo se supera antes de esa vela roja, se descarta.
  3) Espera una vela de 1h CERRADA que supere ese maximo (basta la mecha).
  4) check_braids() devuelve el plan SHORT; execute_entry() decide mercado o
     stop limite en la SMA20(5m) y calcula el apalancamiento.
  Se borra si el precio llega a la EMA200(1h) antes de superar el maximo.
  Sobrecompra y perdida de volatilidad NO filtran la entrada: solo se informan.
"""

import asyncio
import json
import logging
import os

import script
from utils import strategy
from utils.indicators import sma, ema, williams_r

log = logging.getLogger("bingx_bot.braid")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRAID_FILE = os.path.join(ROOT, "json", "short_braid_tracking.json")

H1 = 3_600_000
H4 = 4 * H1
MARK = "TRENZADO_L1"

# Funciones originales que se envuelven mas abajo
_resolver = strategy.resolver_direccion
_evaluate = strategy.evaluate_symbol
_scan = script._scan_and_collect_plans


# ----------------------------------------------------------------------
# Registro JSON
# ----------------------------------------------------------------------
def _load() -> list:
    try:
        with open(BRAID_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except FileNotFoundError:
        return []


def _save(items: list) -> None:
    os.makedirs(os.path.dirname(BRAID_FILE), exist_ok=True)
    tmp = BRAID_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2, ensure_ascii=False)
    os.replace(tmp, BRAID_FILE)


def remove(symbol: str, demo: bool) -> None:
    _save([r for r in _load() if not (r["symbol"] == symbol and r["demo"] == demo)])


def register(plan: dict, demo: bool) -> None:
    """`plan` necesita symbol, vela_a_ts, vela_a_high y perdida_volatilidad."""
    items = _load()
    if any(r["symbol"] == plan["symbol"] and r["demo"] == demo for r in items):
        return
    items.append({
        "symbol": plan["symbol"],
        "demo": demo,
        "signal_ts": int(plan["vela_a_ts"]),
        "max_high_1h": float(plan["vela_a_high"]),
        "signal_volatility_loss": bool(plan.get("perdida_volatilidad")),
    })
    _save(items)
    log.info("[Trenzado] %s en seguimiento | maximo 1h=%.8f", plan["symbol"], plan["vela_a_high"])


# ----------------------------------------------------------------------
# Seguimiento
# ----------------------------------------------------------------------
def evaluate_state(rec: dict, df_1h, ema200_1h, df_4h):
    """
    Recorre las velas 1h posteriores a la senal.
    Devuelve ("wait"|"remove"|"enter", ts_vela_ruptura, maximo_vigente).
    """
    start = rec["signal_ts"] + H1
    maximo = rec["max_high_1h"]

    red = df_4h[(df_4h["ts"] >= start) & (df_4h["close"] < df_4h["open"])]
    red_closed_at = int(red["ts"].iloc[0]) + H4 if len(red) else None

    last = len(df_1h) - 1
    for i in range(len(df_1h)):
        ts = int(df_1h["ts"].iloc[i])
        if ts < start:
            continue
        if float(df_1h["low"].iloc[i]) <= float(ema200_1h.iloc[i]):
            return "remove", None, maximo
        high = float(df_1h["high"].iloc[i])
        if high <= maximo:
            continue
        if red_closed_at is None or ts < red_closed_at:
            return "remove", None, maximo   # supera el maximo sin vela roja 4h: se descarta
        elif i == last:
            return "enter", ts, maximo
        else:
            return "remove", None, maximo   # ruptura antigua: no se entra tarde
    return "wait", None, maximo


def _wr_text(df, idx: int, label: str) -> str:
    h, l, c = df["high"], df["low"], df["close"]
    w6 = float(williams_r(h, l, c, 6).iloc[idx])
    w12 = float(williams_r(h, l, c, 12).iloc[idx])
    same = "COINCIDEN" if w6 == w12 else "distintos"
    return f"W%R {label}: 6={w6:.2f}, 12={w12:.2f} ({same})"


async def _build_plan(exchange, rec: dict, df_1h, breakout_ts: int):
    symbol = rec["symbol"]
    df_15m, err15 = await strategy._fetch_closed_df(exchange, symbol, "15m", 1200, 1200)
    df_5m, err5 = await strategy._fetch_closed_df(exchange, symbol, "5m", 1200, 1200)
    if df_15m is None or df_5m is None:
        log.warning("[Trenzado] %s: %s", symbol, err15 or err5)
        return None

    idx = {}
    for name, df in (("15m", df_15m), ("5m", df_5m)):
        window = df[(df["ts"] >= breakout_ts) & (df["ts"] < breakout_ts + H1)]
        if window.empty:
            return None
        idx[name] = int(window["high"].idxmax())

    rsi_15m, _ = strategy.medir_rsi6_verde_hacia_atras(df_15m, idx["15m"])
    rsi_5m, _ = strategy.medir_rsi6_verde_hacia_atras(df_5m, idx["5m"])
    loss = strategy.perdida_volatilidad(rsi_15m, rsi_5m)

    nota = " | ".join([
        "TRENZADO L1 -> SHORT",
        _wr_text(df_5m, idx["5m"], "5m"),
        _wr_text(df_15m, idx["15m"], "15m"),
        _wr_text(df_1h, len(df_1h) - 1, "1h"),
    ])

    return {
        "symbol": symbol,
        "direccion": "short",
        "patron_4h": "L1_TRENZADO",
        "es_maximo_round": True,
        "gran_slam": False,
        "max_high_5m": float(df_5m["high"].iloc[idx["5m"]]),
        "ma20_5m_value": float(sma(df_5m["close"], 20).iloc[-1]),
        "ema200_5m_value": float(ema(df_5m["close"], 200).iloc[-1]),
        "rsi6_15m": rsi_15m,
        "rsi6_5m": rsi_5m,
        "perdida_volatilidad": loss,
        "dir_nota": nota,
    }


async def check_braids(exchange, demo: bool) -> list:
    """`exchange` = conexion de MERCADO. Devuelve los planes SHORT listos."""
    plans = []
    for rec in [r for r in _load() if r["demo"] == demo]:
        symbol = rec["symbol"]
        try:
            df_1h, err = await strategy._fetch_closed_df(exchange, symbol, "1h", 1200, 1200)
            df_4h, err4 = await strategy._fetch_closed_df(exchange, symbol, "4h", 200, 1)
            if df_1h is None or df_4h is None:
                log.warning("[Trenzado] %s: %s", symbol, err or err4)
                continue
            state, ts, maximo = evaluate_state(rec, df_1h, ema(df_1h["close"], 200), df_4h)
            if state == "remove":
                remove(symbol, demo)
                log.info("[Trenzado] %s sale del seguimiento", symbol)
            elif state == "enter":
                plan = await _build_plan(exchange, rec, df_1h, ts)
                if plan:
                    remove(symbol, demo)   # una sola oportunidad de entrada
                    plans.append(plan)
            else:
                log.info("[Trenzado] %s en espera | maximo=%.8f", symbol, maximo)
        except Exception as exc:
            log.error("[Trenzado] Error revisando %s: %s", symbol, exc)
    return plans


# ----------------------------------------------------------------------
# Enganches sobre script.py y strategy.py
# ----------------------------------------------------------------------
def resolver_direccion(info11, rsi_15m, rsi_5m, precio_ref):
    if info11["tipo"] == "L1" and info11.get("trenzado_abajo"):
        sin_trenzado = {**info11, "trenzado_abajo": False}
        result = _resolver(sin_trenzado, rsi_15m, rsi_5m, precio_ref)
        if result[0] == "long":            # pasa sobrecompra y EMA200(4h)
            return "long", MARK, False     # sigue hasta la singularidad
        return result
    return _resolver(info11, rsi_15m, rsi_5m, precio_ref)


async def evaluate_symbol(exchange, symbol):
    plan, step = await _evaluate(exchange, symbol)
    if plan and plan.get("dir_nota") == MARK:
        register(plan, script._env_flag("BINGX_DEMO_SHORT"))
        return None, 11                    # el LONG se descarta
    return plan, step


async def scan_and_collect_plans(market_exchange, allowed, excl_short, excl_long):
    plans = await _scan(market_exchange, allowed, excl_short, excl_long)
    braids = await check_braids(market_exchange, script._env_flag("BINGX_DEMO_SHORT"))
    used = set(excl_short) | {p["symbol"] for p in plans if p["direccion"] == "short"}
    return plans + [p for p in braids if p["symbol"] in allowed and p["symbol"] not in used]


if __name__ == "__main__":
    strategy.resolver_direccion = resolver_direccion
    strategy.evaluate_symbol = evaluate_symbol
    script._scan_and_collect_plans = scan_and_collect_plans
    try:
        asyncio.run(script.main())
    except Exception as exc:
        script.log.error("El bot se cayó: %s: %s", type(exc).__name__, str(exc)[:500])
        raise
