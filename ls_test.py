"""
Prueba offline del ciclo de ls_bot.py con un cliente Alpaca falso: no toca ninguna cuenta, no usa la red y no escribe en
los ficheros reales. Cubre: entradas en cola para la apertura, simbolo BRK-B -> BRK.B, corto no prestable, no duplicar,
orden de entrada no ejecutada, desvio frente a la apertura oficial, salida en cola para la apertura del dia habil 21,
orden de salida caducada -> se reenvia, orden CLS antigua -> se cancela y sustituye, conciliacion de precios, signo del
retorno en cortos y aviso de noches sin ejecucion.

Uso:  python ls_test.py
"""
import csv
import json
import os
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

for _k in ("ALPACA_KEY", "ALPACA_SECRET", "RESEND_API_KEY", "EMAIL_TO"):     # config.py los exige al importar
    os.environ.setdefault(_k, "offline-test")

import ls_bot  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")


class FakeClient:
    def __init__(self):
        self.orders, self.closed, self.positions = {}, [], {}

    def get_account(self):
        return NS(equity="100000", account_number="LS-FAKE")

    def get_all_positions(self):
        return list(self.positions.values())

    def submit_order(self, req):
        if "OPG" in str(req.time_in_force).upper() and req.symbol in getattr(self, "reject_opg", ()):
            raise RuntimeError("order_time_in_force opg not supported")
        o = NS(id=f"o{len(self.orders) + 1}", symbol=req.symbol, qty=req.qty, tif=str(req.time_in_force).upper(),
               sign=1 if "BUY" in str(req.side).upper() else -1, status="accepted", filled_at=None, filled_avg_price=None)
        self.orders[o.id] = o
        return o

    def get_order_by_id(self, oid):
        return self.orders[oid]

    def fill(self, o, price, when):
        """Simula la ejecucion de una orden en cola."""
        o.status, o.filled_at, o.filled_avg_price = "filled", when, str(price)
        if o.symbol in self.positions:                    # orden de salida
            self.positions.pop(o.symbol)
        else:                                             # orden de entrada
            self.positions[o.symbol] = NS(symbol=o.symbol, qty=str(o.sign * o.qty), avg_entry_price=str(price),
                                          current_price=str(price), market_value=str(o.sign * o.qty * price))

    def cancel_order_by_id(self, oid):
        self.orders[oid].status = "canceled"

    def get_orders(self, req):
        return [NS(filled_at=datetime(2026, 12, 10, 14, 30, tzinfo=timezone.utc), filled_avg_price="108.0")]


class FakeTrading:
    def get_asset(self, sym):
        return NS(shortable=sym != "HARD", easy_to_borrow=sym != "HARD")


def weekdays(a: date, b: date) -> list[date]:
    return [a + timedelta(days=k) for k in range((b - a).days + 1) if (a + timedelta(days=k)).weekday() < 5]


def cand(t, side, strength):
    return {"ticker": t, "side": side, "strength": strength, "surprise_px": side * strength, "surprise_pct": side * 10.0,
            "event_date": "2026-11-09", "reaction_day": "2026-11-09", "entry_day": "2026-11-10"}


def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    ls_bot.STATE, ls_bot.CLOSED, ls_bot.EQUITY, ls_bot.MISSED = (tmp / n for n in ("s.json", "c.csv", "e.csv", "m.csv"))
    fake = FakeClient()
    ls_bot._ls_client = lambda: fake
    ls_bot._get_trading_client = lambda: FakeTrading()
    ls_bot.sp500_tickers = lambda: []
    ls_bot.LS_ENTRY_OPG_EVERY = 0                      # experimento OPG desactivado salvo en su propia prueba
    ls_bot.trading_calendar = weekdays
    ls_bot.official_price = lambda t, d, field: 99.5 if field == "Open" else 111.0

    def last_price(sym):
        if sym == "NOPE":
            raise RuntimeError("asset not found for NOPE")
        return 100.0

    ls_bot._last_price = last_price
    cands = [cand("AAA", 1, 5.0), cand("BRK-B", 1, 3.0), cand("DEAD", 1, 2.0), cand("SHRT", -1, 4.0), cand("HARD", -1, 2.0),
             cand("NOPE", 1, 1.0)]
    ls_bot.find_candidates = lambda asof, tk: cands
    state = lambda: json.loads(ls_bot.STATE.read_text())
    missed = lambda: list(csv.DictReader(open(ls_bot.MISSED, encoding="utf-8")))
    d1 = date(2026, 11, 10)

    # noche previa a la sesion d1: las entradas quedan en cola para la apertura
    ls_bot.run(d1)
    st = state()
    assert set(st["positions"]) == {"AAA", "BRK-B", "DEAD", "SHRT"}, st["positions"]
    assert {o.symbol for o in fake.orders.values()} == {"AAA", "BRK.B", "DEAD", "SHRT"}                # simbolo Alpaca
    assert all(o.qty == 50 and "DAY" in o.tif for o in fake.orders.values())                           # 5 % de 100.000 a 100 $
    assert {o.symbol: o.sign for o in fake.orders.values()}["SHRT"] == -1
    assert all(p["entry_date"] == "2026-11-10" and p["exit_date"] == "2026-12-08" for p in st["positions"].values())
    assert {m["ticker"] for m in missed()} == {"HARD", "NOPE"}, missed()
    assert [r["date"] for r in csv.DictReader(open(ls_bot.EQUITY, encoding="utf-8"))] == ["2026-11-09"]  # cierre anterior
    print("OK noche 1: 4 ordenes en cola, simbolo BRK.B, corto no prestable y activo inexistente registrados; salida 2026-12-08")

    # misma noche otra vez: no duplica
    ls_bot.run(d1)
    assert len(fake.orders) == 4, "duplico ordenes"
    print("OK repeticion: no duplica entradas ni el registro del dia")

    # apertura de d1: tres ordenes se ejecutan a 100; la de DEAD se cancela
    opened = datetime(2026, 11, 10, 14, 30, tzinfo=timezone.utc)
    for o in list(fake.orders.values()):
        if o.symbol == "DEAD":
            o.status = "canceled"
        else:
            fake.fill(o, 100.0, opened)
    ls_bot.find_candidates = lambda asof, tk: []

    # noche siguiente: comprueba las entradas
    ls_bot.run(date(2026, 11, 11))
    st = state()
    assert set(st["positions"]) == {"AAA", "BRK-B", "SHRT"}, st["positions"]
    assert any(m["ticker"] == "DEAD" and "no ejecutada" in m["reason"] for m in missed())
    assert abs(st["positions"]["AAA"]["entry_slip_bp"] - 50.3) < 0.1                                    # compro 0,5 % sobre la apertura
    assert abs(st["positions"]["SHRT"]["entry_slip_bp"] + 50.3) < 0.1                                   # vendio en corto mas caro: a favor
    print("OK noche 2: ejecuciones comprobadas, orden cancelada retirada, desvio frente a la apertura medido")

    # noche previa a la sesion de salida del backtest (dia 20): aun no se sale; se han saltado noches: debe avisar
    exit_d = date(2026, 12, 8)
    ls_bot.run(exit_d)
    st = state()
    assert not any(p.get("closing") for p in st["positions"].values()) and len(fake.orders) == 4
    assert any(m["ticker"] == "*" and "no corrio" in m["reason"] for m in missed())
    print("OK dia 20: sin ordenes de salida todavia, aviso de noches sin ejecucion")

    # noche previa al dia 21: ordenes DAY en cola (nunca CLS), que se ejecutan en la apertura
    ls_bot.run(date(2026, 12, 9))
    st = state()
    outs = [o for o in fake.orders.values() if o.id not in ("o1", "o2", "o3", "o4")]
    assert {o.symbol: o.sign for o in outs} == {"AAA": -1, "BRK.B": -1, "SHRT": 1}, outs              # vender largos, recomprar el corto
    assert all("DAY" in o.tif and "CLS" not in o.tif for o in outs)
    assert all(p.get("closing") and p["closing_kind"] == "apertura" for p in st["positions"].values()) and not ls_bot.CLOSED.exists()
    print("OK dia 21: 3 ordenes DAY en cola para la apertura, posiciones aun abiertas")

    # apertura del dia 21: AAA y SHRT se ejecutan a 110; la orden de BRK.B caduca
    opened_exit = datetime(2026, 12, 9, 14, 30, tzinfo=timezone.utc)
    for o in outs:
        if o.symbol == "BRK.B":
            o.status = "expired"
        else:
            fake.fill(o, 110.0, opened_exit)

    # noche siguiente: registra los cierres y reenvia la orden de BRK.B
    ls_bot.run(date(2026, 12, 10))
    st = state()
    assert set(st["positions"]) == {"BRK-B"} and st["positions"]["BRK-B"].get("closing"), st["positions"]
    retry = [o for o in fake.orders.values() if o.symbol == "BRK.B" and o.status == "accepted" and o.sign == -1]
    assert len(retry) == 1 and "DAY" in retry[0].tif
    fake.fill(retry[0], 108.0, datetime(2026, 12, 10, 14, 30, tzinfo=timezone.utc))
    ls_bot.run(date(2026, 12, 11))
    assert state()["positions"] == {}
    rows = {r["ticker"]: r for r in csv.DictReader(open(ls_bot.CLOSED, encoding="utf-8"))}
    a, s, b = rows["AAA"], rows["SHRT"], rows["BRK-B"]
    assert a["exit_type"] == "apertura" and a["exit_price_source"] == "fill" and a["exit_price"] == "110.00"
    assert a["exit_date"] == "2026-12-09" and a["days_held"] == "29" and a["planned_exit"] == "2026-12-08"
    assert abs(float(a["return_pct"]) - 0.10) < 1e-6                                                    # largo: +10 %
    assert abs(float(s["return_pct"]) + 0.10) < 1e-6                                                    # corto: precio sube -> -10 %
    assert abs(float(a["exit_slip_bp"]) + 1055.3) < 0.1 and abs(float(s["exit_slip_bp"]) - 1055.3) < 0.1   # frente a la apertura oficial 99,5
    assert abs(float(a["entry_slip_bp"]) - 50.3) < 0.1
    assert b["exit_type"] == "apertura" and b["exit_price"] == "108.00" and b["exit_date"] == "2026-12-10"
    print("OK cierres: precios reales, signo del corto, desvio frente a la apertura oficial, orden caducada reenviada")

    # orden CLS antigua aun viva (estado previo a este cambio): se cancela y se sustituye por una DAY
    n0 = len(fake.orders)
    fake.positions["OLD"] = NS(symbol="OLD", qty="10", avg_entry_price="50", current_price="51", market_value="510")
    fake.orders["old1"] = NS(id="old1", symbol="OLD", qty=10, tif="CLS", sign=-1, status="accepted", filled_at=None,
                             filled_avg_price=None)
    st = state()
    st["positions"]["OLD"] = {"side": 1, "event_date": "2026-11-09", "entry_date": "2026-11-10", "exit_date": "2026-12-11",
                              "surprise_px": 1.0, "surprise_pct": 5.0, "qty": 10, "closing": "old1", "entry_px": 50.0,
                              "entry_fill": 50.0, "entry_slip_bp": 0.0, "entry_open": 50.0}
    ls_bot.STATE.write_text(json.dumps(st))
    ls_bot.run(date(2026, 12, 14))
    assert fake.orders["old1"].status == "canceled"
    new = [o for k, o in fake.orders.items() if k != "old1" and o.symbol == "OLD"]
    assert len(new) == 1 and "DAY" in new[0].tif and state()["positions"]["OLD"]["closing_kind"] == "apertura"
    print("OK orden CLS antigua: cancelada y sustituida por una orden en la apertura")
    fake.positions.pop("OLD"), fake.orders.pop(new[0].id)
    st = state()
    st["positions"].pop("OLD")
    ls_bot.STATE.write_text(json.dumps(st))

    # experimento OPG: todas las entradas como OPG; una rechazada -> DAY; una caducada -> se reintenta como DAY un dia tarde
    ls_bot.LS_ENTRY_OPG_EVERY = 1
    fake.reject_opg = {"RJ"}
    ls_bot.find_candidates = lambda asof, tk: [dict(cand(t, 1, 5.0 - k), event_date="2026-12-14", entry_day="2026-12-15")
                                               for k, t in enumerate(("OK1", "RJ", "EXP"))]
    ls_bot.run(date(2026, 12, 15))
    st = state()["positions"]
    assert {t: p["entry_tif"] for t, p in st.items()} == {"OK1": "opg", "RJ": "day", "EXP": "opg"}, st
    tifs = {o.symbol: o.tif for o in fake.orders.values() if o.symbol in ("OK1", "RJ", "EXP")}
    assert "OPG" in tifs["OK1"] and "DAY" in tifs["RJ"] and "OPG" in tifs["EXP"], tifs
    for o in fake.orders.values():
        if o.symbol == "EXP":
            o.status = "expired"
        elif o.symbol in ("OK1", "RJ"):
            fake.fill(o, 100.0, datetime(2026, 12, 15, 14, 30, tzinfo=timezone.utc))
    ls_bot.run(date(2026, 12, 16))                                                                      # reintento de EXP
    st = state()
    assert st["positions"]["EXP"]["entry_tif"] == "day" and "EXP|2026-12-14" in st["force_day"], st["positions"]["EXP"]
    assert st["positions"]["OK1"]["entry_tif"] == "opg" and "entry_slip_bp" in st["positions"]["OK1"]
    assert any(m["ticker"] == "EXP" and "OPG no ejecutada" in m["reason"] for m in missed())
    print("OK experimento OPG: orden OPG, rechazo -> DAY, caducada -> reintento DAY")
    ls_bot.LS_ENTRY_OPG_EVERY = 0
    ls_bot.find_candidates = lambda asof, tk: []
    hdr = open(ls_bot.CLOSED, encoding="utf-8").readline().strip().split(",") if ls_bot.CLOSED.exists() else []
    assert hdr[-1] == "entry_tif", hdr
    print("OK diario: columna entry_tif")

    # con el mercado abierto (lanzado a mano) las ordenes son inmediatas y el dia registrado es hoy
    ls_bot.find_candidates = lambda asof, tk: [dict(cand("ZZZ", 1, 9.0), event_date="2026-12-09", entry_day="2026-12-10")]
    ls_bot.run(date(2026, 12, 10), market_open=True)
    assert "ZZZ" in state()["positions"]
    assert "2026-12-10" in [r["date"] for r in csv.DictReader(open(ls_bot.EQUITY, encoding="utf-8"))]
    print("OK mercado abierto: entrada inmediata y registro con fecha de hoy")
    print("TODO OK")


if __name__ == "__main__":
    main()
