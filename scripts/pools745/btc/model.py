"""Re-use a same-direction entry ticket on the day a BTC cycle exits."""

from contextlib import contextmanager

from scripts.pools76.joint import check


EXIT_REASONS = {"signal", "stop", "gap"}


@contextmanager
def same_day_reentry(sim, events):
    """Permit one existing same-side ticket after a same-day cycle exit.

    This does not create tickets or alter entry qualification. It only removes
    the daily per-symbol block for a ticket already emitted by the baseline
    signal table, when the prior cycle exited earlier that day in the same
    direction.
    """
    factory = sim.account_type

    def wrapped_factory(*args, **kwargs):
        book = factory(*args, **kwargs)
        original_exit = book.exit
        original_order = book.order
        exited = {}
        used = set()

        def exit_cycle(date, key, reason):
            position = book.positions[key]
            cycle = book.current[key]["cycle"]
            result = original_exit(date, key, reason)
            if key[0] == "BTC01" and reason in EXIT_REASONS:
                exited[key] = (date, position.side, reason, cycle)
            return result

        def order(date, ticket, panel, price, row):
            key = ticket.key
            record = exited.get(key)
            allowed = (
                ticket.market == "BTC01"
                and
                not ticket.addon
                and record is not None
                and date == record[0]
                and ticket.side == record[1]
                and key in book.blocked
                and (date, key) not in used
            )
            if not allowed:
                return original_order(date, ticket, panel, price, row)
            book.blocked.remove(key)
            try:
                accepted = original_order(date, ticket, panel, price, row)
            finally:
                book.blocked.add(key)
            used.add((date, key))
            events.append(
                {
                    "date": date,
                    "market": ticket.market,
                    "symbol": ticket.symbol,
                    "side": ticket.side,
                    "exit_reason": record[2],
                    "closed_cycle": record[3],
                    "reopened": bool(accepted),
                }
            )
            return accepted

        book.exit = exit_cycle
        book.order = order
        return book

    sim.account_type = wrapped_factory
    try:
        yield
    finally:
        sim.account_type = factory


def passes(net_delta, closed_delta, dd_delta, new_halt):
    return net_delta > 1e-6 and closed_delta > 1e-6 and dd_delta <= 1e-9 and not new_halt


def validate_candidate_events(events):
    for event in events:
        check(event["market"] == "BTC01", "Non-BTC candidate event")
        check(event["side"] in (-1, 1), "Invalid re-entry direction")
