"""Errors raised by the stock ledger. All are ValueErrors so callers can catch one type."""


class PosError(ValueError):
    pass


class NotFound(PosError):
    pass


class InsufficientStock(PosError):
    pass


class ClosedDayError(PosError):
    pass


class DayNotBalanced(PosError):
    def __init__(self, report):
        self.report = report
        super().__init__(
            f"{report.business_date} can't be closed: "
            f"{len(report.deficits)} movement(s) took stock that wasn't there"
        )
