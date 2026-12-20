"""Independent arithmetic and chronology checks with fictional minute bars."""
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta
import unittest

from app import argos_liquidity as liq, argos_ledger46 as ledger
from app.argos_forward import DEFAULT
from app.argos_timing import KST


CODE = "980001"
DAY = "2022-01-03"
START = datetime(2022,1,3,10,0,tzinfo=KST)
CLOCK = [(START+timedelta(minutes=i)).isoformat() for i in range(6)]


def sample(volumes=(99, 200, 0, 500, 100), price=10000):
    data = [(price,price+60,price-40,price,v) for v in volumes]
    cfg = liq.settings()
    ticks = liq.proxies(CODE, DAY, CLOCK, 0, len(data), 1, data, cfg)
    return dict(at=CLOCK[0], order_at=CLOCK[0], live=False, ticks=ticks,
                interval_minutes=len(data), execution=liq.EXECUTION, liquidity=cfg)


def settle(account, frame, target=1000, delay=0):
    rejected = Counter()
    ledger._step(account, frame, CLOCK[frame["interval_minutes"]], {CODE:target},
                 {CODE:10000}, delay, liq.EXECUTION, rejected)
    return rejected


class Liquidity(unittest.TestCase):
    def test_slices_account_for_spread_impact_commission_and_expiry(self):
        account = ledger.Account(1_000_000, fee_bps=10, tax_bps=20, slippage_bps=5, impact_bps=2)
        rejected = settle(account, sample())
        self.assertEqual([r["qty"] for r in account.receipts], [2,3,1])
        # 10,000 + 5 fixed + 10 from price range + 2 market impact, floor fees per slice.
        self.assertEqual(account.cash, 1_000_000-6*10017-60)
        self.assertEqual(sum(f["slippage"] for f in account.receipts),90)
        self.assertEqual(sum(f["impact"] for f in account.receipts),12)
        order, = account.orders.values()
        self.assertEqual((order["status"],order["remaining"],account.reserved),("expired",4,0))
        self.assertEqual((rejected["expired"],account.positions), (1,{CODE:6}))
        self.assertEqual(ledger.Account.restore(account.checkpoint()).checkpoint(),account.checkpoint())
        self.assertEqual(ledger._reprice(account,{CODE:10000},1)["profit"], -162)

    def test_sell_slices_reduce_positions_tax_and_block_negative_price(self):
        account = ledger.Account(1_000_000, fee_bps=10, tax_bps=20, slippage_bps=5, impact_bps=2)
        account.positions, account.basis, account.cash = {CODE:10},{CODE:100000},900000
        settle(account, sample(), 0)
        self.assertEqual(account.cash, 900000+6*9983-(19+29+9)-(39+59+19))
        self.assertEqual((account.positions,account.basis), ({CODE:4},{CODE:40000}))
        self.assertEqual(account.snapshot()["reserved_shares"],{})
        self.assertEqual(ledger._price("sell",2,1,account.costs,range_cost=50)["price"],1)

    def test_late_arrival_skips_first_minute_and_never_reuses_volume(self):
        account = ledger.Account(1_000_000)
        frame = sample((500, 200, 0, 0, 0))
        frame["ticks"].append(dict(frame["ticks"][1],id="second-id"))
        settle(account,frame,delay=60000)
        self.assertEqual([r["qty"] for r in account.receipts],[2])
        self.assertEqual(account.receipts[0]["available"],CLOCK[2])

    def test_one_minute_expiry_and_empty_capacity(self):
        for delay, volume, qty in [(0,99,0),(0,100,1),(59999,100,0),(60000,100,0)]:
            with self.subTest(delay=delay, volume=volume):
                account = ledger.Account(1_000_000)
                settle(account,sample((volume,)),delay=delay)
                self.assertEqual(account.positions.get(CODE,0),qty)
                self.assertEqual(account.reserved,0)
                self.assertFalse(account.pending)

    def test_full_fill_stops_later_slices(self):
        account = ledger.Account(1_000_000)
        settle(account,sample((500,)*5))
        self.assertEqual([r["qty"] for r in account.receipts],[3,3,3,1])
        self.assertEqual(account.positions[CODE],10)
        self.assertEqual(next(iter(account.orders.values()))["status"],"filled")

    def test_boundary_exception_does_not_relax_legacy_evidence(self):
        account = ledger.Account(1_000_000)
        account.submit("oid",CODE,"buy",2,10000,CLOCK[0],CLOCK[1])
        event = sample((200,))["ticks"][0]
        self.assertFalse(account.execute(event))
        self.assertFalse(account.execute(dict(event,execution="legacy")))
        self.assertTrue(account.execute(event,minute=True))

    def test_invalid_size_or_policy_rejected(self):
        for key,val in (("participation_bps",0),("participation_bps",10001),("max_slice",11),
                        ("max_slice",True),("range_bps",-1),("range_bps",10001),("other",0)):
            with self.assertRaises(ValueError):
                liq.settings(dict(liq.DEFAULT,**{key:val}))
        frame = sample()
        frame["ticks"][0]["volume"] += 1
        with self.assertRaises(ValueError):
            settle(ledger.Account(1_000_000),frame)
        with self.assertRaises(ValueError):
            settle(ledger.Account(1_000_000),dict(sample(),live=True))

    def test_training_uses_the_same_settlement_and_liquidation_limits(self):
        frame = sample()
        state = dict(cash=1000000,positions={},equity=1000000,peak=1000000)
        now = (START,{CODE:(10000,)})
        nxt = (START+timedelta(minutes=5),{CODE:(10050,)})
        for policy in ("carry","liquidate"):
            transition = liq.training_step([[frame,dict(at=CLOCK[5])]], dict(DEFAULT,policy=policy))
            after,gains,fills = transition(now,nxt,deepcopy(state),{CODE:1000})
            account = ledger.Account(1000000)
            if policy=="carry":
                settle(account,frame)
            self.assertEqual(after["positions"],account.positions)
            self.assertEqual((after["cash"],fills),(account.cash,len(account.receipts)))
            self.assertEqual(gains[CODE],account.equity({CODE:10050})-1000000)
