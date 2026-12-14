"""Pure helpers for finance reporting."""


def finance_totals_by_currency(rows):
    """Aggregate integer minor units without mixing unlike currencies.

    ``rows`` contains (currency, entry_type, amount_minor) tuples, usually
    produced by a grouped SQL query.
    """
    totals = {}
    for currency, entry_type, amount_minor in rows:
        bucket = totals.setdefault(currency, {"income_minor": 0, "expense_minor": 0, "net_minor": 0})
        if entry_type == "income":
            bucket["income_minor"] += int(amount_minor or 0)
        elif entry_type == "expense":
            bucket["expense_minor"] += int(amount_minor or 0)
    for bucket in totals.values():
        bucket["net_minor"] = bucket["income_minor"] - bucket["expense_minor"]
    return totals
