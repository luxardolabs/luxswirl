"""Percentages as a person reads them."""


def shown_percent(percent: float, digits: int) -> float:
    """`percent` rounded to `digits` places, except that nothing under 100 is
    rounded up to it: 100 % says that nothing failed."""
    shown = round(percent, digits)
    if shown >= 100 > percent:
        return round(100 - 10.0**-digits, digits)
    return shown
