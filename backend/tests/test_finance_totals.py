from app.finance_utils import finance_totals_by_currency


def test_finance_totals_keep_currencies_separate():
    grouped = [
        ("USD", "income", 12000),
        ("USD", "expense", 2500),
        ("SDG", "income", 900000),
        ("SDG", "expense", 100000),
    ]
    totals = finance_totals_by_currency(grouped)
    assert totals == {
        "USD": {"income_minor": 12000, "expense_minor": 2500, "net_minor": 9500},
        "SDG": {"income_minor": 900000, "expense_minor": 100000, "net_minor": 800000},
    }


def test_finance_totals_handles_empty_and_unknown_types_safely():
    assert finance_totals_by_currency([]) == {}
    assert finance_totals_by_currency([("EUR", "other", 500)]) == {
        "EUR": {"income_minor": 0, "expense_minor": 0, "net_minor": 0}
    }
