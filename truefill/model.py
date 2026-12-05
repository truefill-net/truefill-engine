from dataclasses import dataclass
from datetime import date, datetime

OPTION = {"OPT", "FOP"}
SUPPORTED = {"STK", "OPT", "FOP", "FUT"}


@dataclass
class Fill:
    """One execution (or an assignment / exercise / expiry booking). qty is signed: + bought, - sold."""
    time: datetime
    account: str
    underlying: str
    symbol: str
    sec: str                    # STK / OPT / FOP / FUT
    expiry: date | None
    strike: float | None
    right: str | None           # "C" / "P"
    qty: float
    price: float
    mult: float
    commission: float           # cost in trade currency (negative = a rebate paid back)
    currency: str
    fx: float                   # trade currency -> base
    code: str = ""              # "" trade, "A" assigned, "Ex" exercised, "Ep" expired, "CA" corporate action
    oc: str = ""                # "O" / "C" from the statement when known
    key: str = ""               # contract id
    uid: str = ""               # IBKR tradeID / transactionID when known (de-duplication across statements)
    gid: str = ""               # grouping id: underlying conid (survives ticker changes), else the underlying symbol
    extra: float = 0.0          # other cash in trade currency (corporate actions: cash in lieu, cash merger proceeds)
    desc: str = ""              # corporate action description
    otime: datetime | None = None   # IBKR order time: legs of one combo order share it
    ibkr_pnl: float | None = None   # IBKR's own realized P&L on this fill, trade currency (Flex fifoPnlRealized / CSV Realized P/L)
    rev: bool = False           # open/close indicator "C;O": the fill closes a position and opens the opposite one (issue #12)

    @property
    def order(self) -> tuple:
        """sort key (issue #12): at the same time a transfer IN comes before trades, a transfer OUT after them."""
        return (self.time, 0 if self.code == "TR" and self.qty > 0 else 2 if self.code == "TR" else 1)

    @property
    def native(self) -> float:
        """cash flow in trade currency, commission included (what IBKR's realized P&L adds up to)."""
        return -self.qty * self.price * self.mult - self.commission + self.extra

    @property
    def cash(self) -> float:
        """cash flow in base currency, commission included (+ received, - paid)."""
        return (-self.qty * self.price * self.mult - self.commission + self.extra) * self.fx

    @property
    def is_option(self) -> bool:
        return self.sec in OPTION

    def label(self) -> str:
        if self.is_option:
            return f"{self.underlying} {self.expiry:%d %b %y} {self.strike:g}{self.right}"
        return self.symbol


@dataclass
class CashItem:
    """Cash Transactions row: dividend, withholding tax, fee, interest... gid set when tied to a security."""
    time: datetime
    account: str
    kind: str                   # dividend / tax / fee / interest / other
    type: str                   # IBKR's type text
    symbol: str
    gid: str | None
    amount: float               # base currency
    desc: str = ""
    uid: str = ""
    conid: str = ""             # the security's own contract id
    ex: date | None = None      # ex-dividend date (dividends / payment in lieu / their withholding tax)
    action: str = ""            # IBKR actionID: links a dividend and its withholding tax
