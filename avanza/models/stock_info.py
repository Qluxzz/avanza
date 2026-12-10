from typing import List, Optional
from pydantic import BaseModel

from .quote import Quote
from .historical_closing_prices import HistoricalClosingPrices
from .listing import Listing


class Sector(BaseModel):
    sectorId: str
    sectorName: str


class ShareInfo(BaseModel):
    value: float
    currency: str
    """ ISO 4217 """


class ReportInfo(BaseModel):
    date: str
    """ YYYY-MM-DD """
    reportType: str


class KeyIndicators(BaseModel):
    """Only numberOfOwners is sent since Avanza moved stocks to market-etf (2026-12-10)."""

    numberOfOwners: int
    reportDate: Optional[str] = None
    """" YYYY-MM-DD """
    volatility: Optional[float] = None
    beta: Optional[float] = None
    priceEarningsRatio: Optional[float] = None
    priceSalesRatio: Optional[float] = None
    evEbitRatio: Optional[float] = None
    returnOnEquity: Optional[float] = None
    returnOnTotalAssets: Optional[float] = None
    equityRatio: Optional[float] = None
    capitalTurnover: Optional[float] = None
    operatingProfitMargin: Optional[float] = None
    netMargin: Optional[float] = None
    marketCapital: Optional[ShareInfo] = None
    equityPerShare: Optional[ShareInfo] = None
    turnoverPerShare: Optional[ShareInfo] = None
    earningsPerShare: Optional[ShareInfo] = None
    dividendsPerYear: Optional[int] = None
    nextReport: Optional[ReportInfo] = None
    previousReport: Optional[ReportInfo] = None


class StockInfo(BaseModel):
    orderbookId: str
    name: str
    isin: str
    instrumentId: Optional[str] = None
    sectors: Optional[List[Sector]] = None
    tradable: str
    listing: Listing
    historicalClosingPrices: HistoricalClosingPrices
    keyIndicators: KeyIndicators
    quote: Quote
    type: str
