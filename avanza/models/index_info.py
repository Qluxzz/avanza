from typing import Any, List, Optional
from pydantic import BaseModel


class Listing(BaseModel):
    shortName: str
    tickerSymbol: str
    countryCode: str
    """ ISO 3166-1 alpha-2 """
    currency: str
    """ ISO 4217 """
    marketPlaceCode: str
    marketPlaceName: str
    tickSizeListId: str
    marketTradesAvailable: bool


class HistoricalClosingPrices(BaseModel):
    oneDay: float
    oneWeek: float
    oneMonth: float
    threeMonths: float
    startOfYear: float
    oneYear: float
    threeYears: float
    fiveYears: float
    tenYears: float
    start: float
    startDate: str
    """ YYYY-MM-DD """


class KeyIndicators(BaseModel):
    numberOfOwners: int
    dividendsPerYear: Optional[int] = None


class Quote(BaseModel):
    last: float
    highest: float
    lowest: float
    change: float
    changePercent: float
    timeOfLast: int
    """ Unix timestamp (millisecond) """
    totalValueTraded: float
    totalVolumeTraded: float
    updated: int
    """ Unix timestamp (millisecond) """


class IndexInfo(BaseModel):
    orderbookId: str
    name: str
    isin: str
    instrumentId: Optional[str] = None
    sectors: Optional[List[Any]] = None
    tradable: str
    listing: Listing
    historicalClosingPrices: HistoricalClosingPrices
    keyIndicators: KeyIndicators
    quote: Quote
    type: str
    """ INDEX """
