"""Offline Kiwoom paper-market assumptions, not a live rate limiter or client."""
from dataclasses import dataclass
import re


def stock(code):
    """Only the demo's six-digit common stock identifiers, no ELW or ETN."""
    if not isinstance(code, str) or not re.fullmatch(r"A?[0-9]{6}", code):
        raise ValueError("unsupported instrument")
    return code[-6:]


def paper_price(symbol, quote_symbol, venue, price):
    if (stock(symbol) != stock(quote_symbol) or venue != "KRX"
            or type(price) is not int or price <= 0):
        raise ValueError("not an executable paper quote")
    return price


def subscriptions(held, pending, candidates, capacity=200):
    """Keep all mandatory subscriptions, then take the ranked candidates in order."""
    mandatory = sorted({stock(s) for group in (held, pending) for s in group})
    if type(capacity) is not int or not len(mandatory) <= capacity <= 200:
        raise ValueError("insufficient capacity for account coverage")
    names = list(dict.fromkeys(mandatory + [stock(s) for s in candidates]))
    return names[:capacity], names[capacity:]


@dataclass(frozen=True)
class Request:
    kind: str
    tr: str
    expires: int
    latency: int = 1


def schedule(requests):
    """Plan one batch on a virtual clock. No actual sleeping or external calls.

    Each task represents one TR call ready at second zero. Reserve capacity for
    cancellations and reconciliation, then order by deadline within priority.
    """
    limits = {"query": 5, "order": 5}
    classes = {"cancel": ("order", 0), "reconcile": ("query", 0),
               "submit": ("order", 1), "backfill": ("query", 2)}
    for req in requests:
        if (req.kind not in classes or not isinstance(req.tr, str) or not req.tr
                or type(req.expires) is not int or type(req.latency) is not int
                or req.latency < 0):
            raise ValueError("invalid mock request")
    usage, next_tr = {}, {}
    slots = [None] * len(requests)
    for i in sorted(range(len(requests)), key=lambda j: (
            classes[requests[j].kind][1], requests[j].expires)):
        req = requests[i]
        pool = classes[req.kind][0]
        second = next_tr.get(req.tr, 0)
        while usage.get((pool, second), 0) >= limits[pool]:
            second += 1
        if second + req.latency >= req.expires:
            continue
        slots[i] = second
        usage[pool, second] = usage.get((pool, second), 0) + 1
        next_tr[req.tr] = second + 1
    return slots
