"""Present-value arithmetic for constant annual streams."""


def pv_annuity(annual: float, rate: float, years: int) -> float:
    """Present value of a constant annual stream.

    PV = annual × (1 − (1+r)^-n) / r

    Args:
        annual: Annual cash flow (£).
        rate: Discount rate (e.g. 0.035 for 3.5%).
        years: Appraisal period in years.

    Returns:
        Present value (£).
    """
    if rate == 0:
        return annual * years
    return float(annual * (1 - (1 + rate) ** (-years)) / rate)
