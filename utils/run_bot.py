"""
Arranca script.py con la entrada de TRENZADO L1 -> SHORT, sin modificar
script.py ni utils/strategy.py.
"""

import asyncio

import script
from utils import braid_tracking, strategy

MARK = "TRENZADO_L1"

_resolver = strategy.resolver_direccion
_evaluate = strategy.evaluate_symbol
_scan = script._scan_and_collect_plans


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
        braid_tracking.register(plan, script._env_flag("BINGX_DEMO_SHORT"))
        return None, 11                    # el LONG se descarta
    return plan, step


async def scan_and_collect_plans(market_exchange, allowed, excl_short, excl_long):
    plans = await _scan(market_exchange, allowed, excl_short, excl_long)
    braids = await braid_tracking.check_braids(market_exchange, script._env_flag("BINGX_DEMO_SHORT"))
    used = set(excl_short) | {p["symbol"] for p in plans if p["direccion"] == "short"}
    return plans + [p for p in braids if p["symbol"] in allowed and p["symbol"] not in used]


strategy.resolver_direccion = resolver_direccion
strategy.evaluate_symbol = evaluate_symbol
script._scan_and_collect_plans = scan_and_collect_plans

if __name__ == "__main__":
    try:
        asyncio.run(script.main())
    except Exception as exc:
        script.log.error("El bot se cayó: %s: %s", type(exc).__name__, str(exc)[:500])
        raise
