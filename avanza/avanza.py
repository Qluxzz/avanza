import os
import pickle
from datetime import date, datetime
import math
import time
from pathlib import Path
from tempfile import gettempdir
from typing import Dict, List, Optional, Sequence, Union

import requests

from avanza.entities import StopLossOrderEvent, StopLossTrigger
from avanza.models import *

from .constants import (
    HttpMethod,
    InsightsReportTimePeriod,
    InstrumentType,
    ListType,
    OrderType,
    Resolution,
    Route,
    TimePeriod,
    TransactionsDetailsType,
    Condition,
    CreditType,
)
from .credentials import (
    backwards_compatible_serialization,
    BaseCredentials,
    SecretCredentials,
)

BASE_URL = "https://www.avanza.se"
MIN_INACTIVE_MINUTES = 30
MAX_INACTIVE_MINUTES = 60 * 24
# How long a stored session is trusted before logging in again. Avanza's real
# lifetime is unknown beyond "under 24 h" (measured 2026-10-03).
SESSION_MAX_AGE_SEC = 8 * 3600


class Avanza:
    def __init__(
        self,
        credentials: Union[BaseCredentials, Dict[str, str]],
        retry_with_next_otp: bool = True,
        quiet: bool = False,
        reset_session: bool = False,
        session_max_age_sec: float = SESSION_MAX_AGE_SEC,
    ):
        """

        Args:

            credentials: Login credentials. Can be multiple variations
                Either an instance of TokenCredentials or of SecretCredentials
                Or a dictionary as the following:
                Using TOTP secret:
                    {
                        'username': 'MY_USERNAME',
                        'password': 'MY_PASSWORD',
                        'totpSecret': 'MY_TOTP_SECRET'
                    }
                Using TOTP code:
                    {
                        'username': 'MY_USERNAME',
                        'password': 'MY_PASSWORD',
                        'totpCode': 'MY_TOTP_CODE'
                    }

            retry_with_next_otp: If

                a) the server responded with 401 Unauthorized when trying to
                   log in, and
                b) the TOTP code used for logging in was generated from a TOTP
                   secret provided in credentials,

                then wait until the next TOTP time-step window and try again
                with the new OTP. Re-retrying with a new OTP prevents a program
                using avanza-api from crashing with a 401 HTTP error if, for
                example, the program is run a second time shortly after it was
                previously run.

            quiet: Do not print a status message if waiting for the next TOTP
                time-step window.

            reset_session: Delete the stored session file so that a new login
                can be performed and a new session file created.

            session_max_age_sec: A stored session older than this is discarded
                and a new login performed, as with `reset_session`.

        """
        if isinstance(credentials, dict):
            credentials: BaseCredentials = backwards_compatible_serialization(
                credentials
            )
        self._retry_with_next_otp = retry_with_next_otp
        self._quiet = quiet
        self._session_max_age_sec = session_max_age_sec

        self._authenticationTimeout = MAX_INACTIVE_MINUTES

        self._session_file_path = Path(gettempdir(), f"{credentials.username}.session.pkl")
        self._session: requests.Session|None = None
        self._security_token: str|None = None

        if reset_session:
            self.__delete_session_data()
        else:
            self.__load_session_data()

        if not self._session or not self._security_token:
            self._session = requests.Session()

            try:
                response_body = self.__authenticate(credentials)
            except requests.exceptions.HTTPError as http_error:
                if (
                    http_error.response.status_code == 401
                    and isinstance(credentials, SecretCredentials)
                    and self._retry_with_next_otp
                ):
                    # Wait for the next TOTP time-step window and try with the new OTP
                    default_otp_interval: int = 30  # We use this pyotp/RFC 6238 default
                    now: float = datetime.now().timestamp()
                    time_to_wait: int = math.ceil(
                        (default_otp_interval - now) % default_otp_interval
                    )
                    if not self._quiet:
                        print(
                            "Server returned 401 when trying to log in. "
                            f"Will retry with the next OTP in {time_to_wait}s..."
                        )
                    time.sleep(time_to_wait)
                    response_body = self.__authenticate(credentials)
                else:
                    raise

            self._authentication_session = response_body["authenticationSession"]
            self._push_subscription_id = response_body["pushSubscriptionId"]
            self._customer_id = response_body["customerId"]

            self.__store_session_data()

    def __authenticate(self, credentials: BaseCredentials):
        if (
            not MIN_INACTIVE_MINUTES
            <= self._authenticationTimeout
            <= MAX_INACTIVE_MINUTES
        ):
            raise ValueError(
                f"Session timeout not in range {MIN_INACTIVE_MINUTES} - {MAX_INACTIVE_MINUTES} minutes"
            )

        data = {
            "maxInactiveMinutes": self._authenticationTimeout,
            "username": credentials.username,
            "password": credentials.password,
        }

        response = self._session.post(
            f"{BASE_URL}{Route.AUTHENTICATION_PATH.value}", json=data
        )

        response.raise_for_status()

        response_body = response.json()

        # No second factor required, continue with normal login
        if response_body.get("twoFactorLogin") is None:
            self._security_token = response.headers.get("X-SecurityToken")
            return response_body["successfulLogin"]

        tfa_method = response_body["twoFactorLogin"].get("method")

        if tfa_method != "TOTP":
            raise ValueError(f"Unsupported two factor method {tfa_method}")

        return self.__validate_2fa(credentials)


    def __delete_session_data(self) -> None:
        """
        Delete the session file, in case the session is invalid for some reason
        (such as it being expired), we should delete the session file before next request.
        """
        self._session = None
        self._security_token = None
        self._session_file_path.unlink(missing_ok=True)

    def __store_session_data(self) -> None:
        """
        Write session data to a file in the temp folder.
        This file can be loaded to make requests to the API without the need
        to go through the authentication pipeline.

        """
        def opener(path, flags):
            return os.open(path, flags, 0o600)

        with open(self._session_file_path, "wb", opener=opener) as file:
            pickle.dump(
                {
                    "session": self._session,
                    "security_token": self._security_token,
                    "created_at": time.time(),
                },
                file,
            )

    def __load_session_data(self) -> None:
        """
        Load stored session data from a file in the temp folder into `self._session` and
        `self._security_token`.

        This allows to make multiple requests without authenticating before each request.

        If the file is missing or invalid, an error message is printed and the instance level
        session object is not set.

        A session older than `session_max_age_sec`, or one stored without a creation time,
        is deleted instead of loaded, so that a new login is performed.

        """

        try:
            with open(self._session_file_path, "rb") as file:
                session_data = pickle.load(file)

            created_at = session_data.get("created_at")
            if created_at is None:
                print(
                    f"Session file {self._session_file_path} has no creation time, "
                    "discarding it"
                )
                self.__delete_session_data()
                return

            age_sec = time.time() - created_at
            if age_sec > self._session_max_age_sec:
                print(
                    f"Session file {self._session_file_path} is {age_sec / 3600:.1f} h old, "
                    f"discarding it (max {self._session_max_age_sec / 3600:.1f} h)"
                )
                self.__delete_session_data()
                return

            self._session = session_data["session"]
            self._security_token = session_data["security_token"]

        except FileNotFoundError:
            print(f"Session file {self._session_file_path} not found, it will be created")
        except Exception as e:
            print(f"Error loading session file {self._session_file_path}: {e}")


    def __validate_2fa(self, credentials: BaseCredentials):
        response = self._session.post(
            f"{BASE_URL}{Route.TOTP_PATH.value}",
            json={"method": "TOTP", "totpCode": credentials.totp_code},
        )

        response.raise_for_status()

        self._security_token = response.headers.get("X-SecurityToken")

        response_body = response.json()

        return response_body

    def __call(
        self, method: HttpMethod, path: str, options=None, return_content: bool = False
    ):
        method_call = {
            HttpMethod.GET: self._session.get,
            HttpMethod.POST: self._session.post,
            HttpMethod.PUT: self._session.put,
            HttpMethod.DELETE: self._session.delete,
        }.get(method)

        if method_call is None:
            raise ValueError(f"Unknown method type {method}")

        data = {}
        if method == HttpMethod.GET:
            data["params"] = options
        else:
            data["json"] = options

        response = method_call(
            f"{BASE_URL}{path}",
            headers={
                "X-SecurityToken": self._security_token,
            },
            **data,
        )

        if response.status_code == 401:
            self.__delete_session_data()

        response.raise_for_status()

        # Some routes like add/remove instrument from a watch list
        # only returns 200 OK with no further data about if the operation succeeded
        if len(response.content) == 0:
            return None

        if return_content:
            return response.content

        return response.json()

    def get_overview(self) -> Overview:
        """Get account and category overviews"""
        return self.__call(HttpMethod.GET, Route.CATEGORIZED_ACCOUNTS.value)

    def get_accounts_positions(self) -> AccountPositions:
        """Get investment positions for all account"""

        return self.__call(HttpMethod.GET, Route.ACCOUNTS_POSITIONS_PATH.value)

    def get_account_performance_chart_data(
        self, url_parameters_ids: list[str], time_period: TimePeriod
    ) -> AccountPositions:
        """Get performance chart for accounts.

        Args:

            url_parameters_ids: Scrambled account ids.
                Can be found in the overview response.

            time_period: Time period to get chart data for

        """
        return self.__call(
            HttpMethod.POST,
            Route.ACCOUNT_PERFORMANCE_CHART_PATH.value,
            {
                "scrambledAccountIds": url_parameters_ids,
                "timePeriod": time_period.value,
            },
        )

    def get_credit_info(self, credit_type: CreditType) -> CreditInfo:
        """Returns creditinfo for accounts
        CreditType->credited for accounts with credit
        CreditType->uncredited for accounts with no credit
        """
        return self.__call(
            HttpMethod.GET, Route.CREDITINFO_PATH.value.format(credit_type)
        )

    def get_watchlists(self) -> List[WatchList]:
        """Get your "Bevakningslistor" """
        return self.__call(HttpMethod.GET, Route.WATCHLISTS_PATH.value)

    def add_to_watchlist(self, instrument_id: str, watchlist_id: str) -> None:
        """Add an instrument to the specified watchlist

        This function returns None if the request was 200 OK,
        but there is no guarantee that the instrument was added to the list,
        verify this by calling get_watchlists()
        """
        return self.__call(
            HttpMethod.POST,
            Route.WATCHLISTS_ADD_PATH.value.format(watchlist_id, instrument_id),
        )

    def remove_from_watchlist(self, instrument_id: str, watchlist_id: str) -> None:
        """Remove an instrument to the specified watchlist

        This function returns None if the request was 200 OK,
        but there is no guarantee that the instrument was removed from the list,
        verify this by calling get_watchlists()
        """
        return self.__call(
            HttpMethod.POST,
            Route.WATCHLISTS_REMOVE_PATH.value.format(watchlist_id, instrument_id),
        )

    def get_fund_info(self, fund_id: str) -> FundInfo:
        """Get info about a fund"""

        return self.__call(HttpMethod.GET, Route.FUND_PATH.value.format(fund_id))

    def get_stock_info(self, stock_id: str) -> StockInfo:
        """Returns info about a stock"""

        return self.get_instrument(InstrumentType.STOCK, stock_id)

    def get_certificate_info(self, certificate_id: str) -> CertificateInfo:
        """Returns info about a certificate"""

        return self.get_instrument(InstrumentType.CERTIFICATE, certificate_id)

    def get_certificate_details(self, certificate_id: str) -> CertificateDetails:
        """Returns additional info about a certificate"""

        return self.get_instrument_details(InstrumentType.CERTIFICATE, certificate_id)

    def get_etf_details(self, etf_id: str) -> EtfDetails:
        return self.get_instrument_details(InstrumentType.EXCHANGE_TRADED_FUND, etf_id)

    def get_warrant_info(self, warrant_id: str) -> WarrantInfo:
        """Returns info about a warrant"""

        return self.get_instrument(InstrumentType.WARRANT, warrant_id)

    def get_warrant_filter(
        self,
        underlying_instruments: Optional[List[str]] = None,
        sub_types: Optional[List[str]] = None,
        issuers: Optional[List[str]] = None,
        directions: Optional[List[str]] = None,
        categories: Optional[List[str]] = None,
        end_dates: Optional[List[str]] = None,
        exposures: Optional[List[str]] = None,
        is_avanza_branded: Optional[bool] = None,
        offset: int = 0,
        limit: int = 20,
        sort_by_field: str = "leverage",
        sort_order: str = "desc",
    ) -> WarrantFilterResult:
        """Search warrants by filter

        Every filter is optional. Omitting one means "do not filter on this",
        which the endpoint expects as an empty list rather than an absent key.

        The accepted values for each filter are returned in `filterOptions` on
        the response, so a call with no arguments enumerates them.

        Args:

            underlying_instruments: orderbook ids of the underlying instruments,
                e.g. ["18986"] for Guld

            sub_types: one or more of "plain_vanilla", "turbo", "knock_out",
                "mini_future"

            issuers: lowercase issuer names, e.g. ["morgan stanley"]

            directions: "long" and/or "short"

            categories: pipe-delimited category paths, e.g.
                ["warrant_asset|equity|root"]

            end_dates: ISO dates, e.g. ["2026-09-08"]

            exposures: e.g. "sweden", "usa", "germany", "denmark", "other"

            is_avanza_branded: restrict to Avanza-branded (AVA) warrants.
                Omitted from the request entirely when None.

            offset: index of the first result, for paging through
                `totalNumberOfOrderbooks`

            limit: maximum number of results to return

            sort_by_field: field to sort on, e.g. "leverage"

            sort_order: "asc" or "desc"
        """

        options = {
            "filter": {
                "underlyingInstruments": underlying_instruments or [],
                "subTypes": sub_types or [],
                "issuers": issuers or [],
                "directions": directions or [],
                "categories": categories or [],
                "endDates": end_dates or [],
                "exposures": exposures or [],
            },
            "sortBy": {"field": sort_by_field, "order": sort_order},
        }

        if is_avanza_branded is not None:
            options["filter"]["isAvanzaBranded"] = is_avanza_branded

        if offset is not None:
            options["offset"] = offset

        if limit is not None:
            options["limit"] = limit

        return self.__call(
            HttpMethod.POST, Route.WARRANT_FILTER_PATH.value, options=options
        )

    def get_index_info(self, index_id: str) -> IndexInfo:
        """Returns info about an index"""

        # Works when sending InstrumentType.STOCK, but not InstrumentType.INDEX
        return self.get_instrument(InstrumentType.STOCK, index_id)

    def get_analysis(self, instrument_id: str):
        """Returns analysis data for an instrument"""

        return self.__call(
            HttpMethod.GET, Route.ANALYSIS_PATH.value.format(instrument_id)
        )

    def get_news(self, instrument_id: str) -> News:
        """Returns latest news data for an instrument"""

        return self.__call(HttpMethod.GET, Route.NEWS_PATH.value.format(instrument_id))

    def get_forum_posts(self, instrument_id: str) -> ForumPosts:
        """Returns latest forum posts for an instrument"""

        return self.__call(HttpMethod.GET, Route.FORUM_PATH.value.format(instrument_id))

    def get_instrument(self, instrument_type: InstrumentType, instrument_id: str):
        """
        Get instrument info
        For more info on return models for this function see functions
        [
            get_stock_info(),
            get_fund_info(),
            get_certificate_info(),
            get_index_info(),
            get_warrant_info()
        ]
        """

        return self.__call(
            HttpMethod.GET,
            Route.INSTRUMENT_PATH.value.format(instrument_type.value, instrument_id),
        )

    def get_instrument_details(
        self, instrument_type: InstrumentType, instrument_id: str
    ):
        """
        Get additional instrument info
        """
        if instrument_type is InstrumentType.EXCHANGE_TRADED_FUND:
            return self.__call(
                HttpMethod.GET, Route.ETF_DETAILS_PATH.value.format(instrument_id)
            )
        else:
            return self.__call(
                HttpMethod.GET,
                Route.INSTRUMENT_DETAILS_PATH.value.format(
                    instrument_type.value, instrument_id
                ),
            )

    def search_for_stock(self, query: str, limit: int = 10) -> SearchResults:
        """Search for a stock

        Args:

            query: can be a ISIN ('US0378331005'),
                name ('Apple'),
                tickerSymbol ('AAPL')

            limit: maximum number of results to return

        """
        return self.search_for_instrument(InstrumentType.STOCK, query, limit)

    def search_for_fund(self, query: str, limit: int = 10) -> SearchResults:
        """Search for a fund

        Args:

            query: can be a ISIN ('SE0012454338'),
                name ('Avanza'),
                tickerSymbol ('Avanza Europa')

            limit: maximum number of results to return

        """

        return self.search_for_instrument(InstrumentType.FUND, query, limit)

    def search_for_certificate(self, query: str, limit: int = 10) -> SearchResults:
        """Search for a certificate

        Args:

            query: can be a ISIN, name or tickerSymbol

            limit: maximum number of results to return

        """

        return self.search_for_instrument(InstrumentType.CERTIFICATE, query, limit)

    def search_for_warrant(self, query: str, limit: int = 10) -> SearchResults:
        """Search for a warrant

        Args:

            query: can be a ISIN, name or tickerSymbol

            limit: maximum number of results to return

        """

        return self.search_for_instrument(InstrumentType.WARRANT, query, limit)

    def search_for_instrument(
        self, instrument_type: InstrumentType, query: str, limit: int = 10
    ):
        """Search for a specific instrument

        Args:

            instrument_type: can be STOCK, FUND, BOND etc

            query: can be a ISIN, name or tickerSymbol

            limit: maximum number of results to return

        """

        options = {
            "query": query,
            "searchFilter": {"types": [instrument_type.value.upper()]},
            "pagination": {"from": 0, "size": limit},
        }
        result = self.__call(
            HttpMethod.POST, Route.INSTRUMENT_SEARCH_PATH.value, options=options
        )
        return result["hits"]

    def get_insider_transactions(self, order_book_id: str) -> InsiderTransactions:

        """Get insider transactions for an orderbook"""
        return self.__call(
            HttpMethod.GET,
            Route.INSIDER_TRANSACTIONS_PATH.value.format(order_book_id)
        )

    def get_order_book(self, order_book_id: str)-> OrderBook:
        """Get info about an orderbook"""
        return self.__call(
            HttpMethod.GET,
            Route.ORDERBOOK_PATH.value.format(order_book_id)
        )

    def get_market_data(self, order_book_id: str)-> MarketData:
        """Marketdata includes current order depth and quote."""
        return self.__call(
            HttpMethod.GET,
            Route.MARKETDATA_PATH.value.format(order_book_id)
        )

    def get_insights_report(
        self, account_ids: list[str], time_period: InsightsReportTimePeriod
    ) -> InsightsReport:
        """Get report about the development of your owned positions during the specified timeperiod"""
        return self.__call(
            HttpMethod.POST,
            Route.INSIGHTS_PATH.value,
            options={"timePeriod": time_period.value, "accountIds": account_ids},
        )

    def get_deals(self):
        """Get currently active deals"""
        return self.__call(HttpMethod.GET, Route.DEALS_PATH.value)

    def get_orders(self):
        """Get currently active orders"""
        return self.__call(HttpMethod.GET, Route.ORDERS_PATH.value)

    def get_inspiration_lists(self) -> List[InspirationListItem]:
        """Get all available inspiration lists

        This returns lists similar to the ones found on:

        https://www.avanza.se/aktier/aktieinspiration.html

        https://www.avanza.se/fonder/fondinspiration.html

        """
        return self.__call(HttpMethod.GET, Route.INSPIRATION_LIST_PATH.value.format(""))

    def get_inspiration_list(self, list_id: Union[ListType, str]) -> InspirationList:
        """Get inspiration list

        Some lists have an id of an enum value described in ListType, but they can also just have a string id.
        An example is hhSK8W1o which corresponds to "Most owned stocks", which isn't described in the ListType enum

        """

        id = list_id.value if isinstance(list_id, ListType) else list_id

        return self.__call(HttpMethod.GET, Route.INSPIRATION_LIST_PATH.value.format(id))

    def get_chart_data(
        self,
        order_book_id: str,
        period: TimePeriod,
        resolution: Optional[Resolution] = None,
    ) -> ChartData:
        """Return chart data for an order book for the specified time period with given resolution"""
        options = {"timePeriod": period.value.lower()}

        if resolution is not None:
            options["resolution"] = resolution.value.lower()

        return self.__call(
            HttpMethod.GET, Route.CHARTDATA_PATH.value.format(order_book_id), options
        )

    def place_order(
        self,
        account_id: str,
        order_book_id: str,
        order_type: OrderType,
        price: float,
        valid_until: date,
        volume: int,
        condition: Condition = Condition.NORMAL,
    ):
        """Place an order

        Returns:

            If the order was successfully placed:

            {
                message: str,
                orderId: str,
                orderRequestStatus: 'SUCCESS'
            }

            If the order was not placed:

            {
                message: str,
                orderRequestStatus: 'ERROR'
            }
        """

        return self.__call(
            HttpMethod.POST,
            Route.ORDER_PLACE_PATH.value,
            {
                "accountId": account_id,
                "orderbookId": order_book_id,
                "side": order_type.value,
                "condition": condition.value,
                "price": price,
                "validUntil": valid_until.isoformat(),
                "volume": volume,
            },
        )

    def place_order_buy_fund(self, account_id: str, order_book_id: str, amount: float):
        """Place a buy order for a fund

        Returns:

            {
                message: str,
                orderId: str,
                accountId: str,
                orderRequestStatus: str
            }
        """

        return self.__call(
            HttpMethod.POST,
            Route.ORDER_PLACE_PATH_BUY_FUND.value,
            {"orderbookId": order_book_id, "accountId": account_id, "amount": amount},
        )

    def place_order_sell_fund(self, account_id: str, order_book_id: str, volume: float):
        """Place a sell order for a fund

        Returns:

            {
                message: str,
                orderId: str,
                accountId: str,
                orderRequestStatus: str
            }
        """

        return self.__call(
            HttpMethod.POST,
            Route.ORDER_PLACE_PATH_SELL_FUND.value,
            {"orderbookId": order_book_id, "accountId": account_id, "volume": volume},
        )

    def place_stop_loss_order(
        self,
        parent_stop_loss_id: str,
        account_id: str,
        order_book_id: str,
        stop_loss_trigger: StopLossTrigger,
        stop_loss_order_event: StopLossOrderEvent,
    ):
        """Place an stop loss order

        Args:

            parent_stop_loss_id: The id of the parent stop loss order. If this is the first stop loss order, this should be "0".

            account_id: A valid account id.

            order_book_id: The order book id of the instrument to place the stop loss order for.

            stop_loss_trigger: The stop loss trigger type.

            stop_loss_order_event: The stop loss order event type.

        Returns:

            If the order was successfully placed:

            {
                status: 'SUCCESS',
                stoplossOrderId: str
            }

            If the order was not placed:

            {
                status: str,
                stoplossOrderId: str
            }
        """

        return self.__call(
            HttpMethod.POST,
            Route.ORDER_PLACE_STOP_LOSS_PATH.value,
            {
                "parentStopLossId": parent_stop_loss_id,
                "accountId": account_id,
                "orderBookId": order_book_id,
                "stopLossTrigger": {
                    "type": stop_loss_trigger.type.value,
                    "value": stop_loss_trigger.value,
                    "validUntil": stop_loss_trigger.valid_until.isoformat(),
                    "valueType": stop_loss_trigger.value_type.value,
                    "triggerOnMarketMakerQuote": stop_loss_trigger.trigger_on_market_maker_quote,
                },
                "stopLossOrderEvent": {
                    "type": stop_loss_order_event.type.value,
                    "price": stop_loss_order_event.price,
                    "volume": stop_loss_order_event.volume,
                    "validDays": stop_loss_order_event.valid_days,
                    "priceType": stop_loss_order_event.price_type.value,
                    "shortSellingAllowed": stop_loss_order_event.short_selling_allowed,
                },
            },
        )

    def edit_order(
        self,
        order_id: str,
        account_id: str,
        price: float,
        valid_until: date,
        volume: int,
    ):
        """Update an existing order

        Returns:

            {
                orderRequestStatus: str,
                message: str,
                parameters: List[str],
                orderId: str
            }
        """

        return self.__call(
            HttpMethod.POST,
            Route.ORDER_EDIT_PATH.value,
            {
                "accountId": account_id,
                "metadata": {"orderEntryMode": "STANDARD"},
                "openVolume": None,
                "orderId": order_id,
                "price": price,
                "validUntil": valid_until.isoformat(),
                "volume": volume,
            },
        )

    def get_order(self, account_id: str, order_id: str):
        """Get an existing order

        Returns:

            {
                "orderId": str,
                "orderbookId": str,
                "side": str,
                "state": str,
                "marketReference": str,
                "price": float,
                "message": str,
                "volume": int,
                "originalVolume": int,
                "accountId": str,
                "condition": str,
                "validUntil": str,
                "modifiable": bool,
                "deletable": bool,
            }
        """

        return self.__call(
            HttpMethod.GET,
            Route.ORDER_GET_PATH.value.format(
                order_id,
                account_id,
            ),
        )

    def get_all_stop_losses(self):
        """Get open stop losses

        Returns:

            [{
                "id": str,
                "status": str,
                "account": {
                    "id": str,
                    "name": str,
                    "type": str,
                    "urlParameterId": str
                },
                "orderbook": {
                    "id": str,
                    "name": str,
                    "countryCode": str,
                    "currency": str,
                    "shortName": str,
                    "type": str
                },
                "hasExcludingChildren": bool,
                "message": str,
                "trigger": {
                    "value": int,
                    "type": str,
                    "validUntil": str,
                    "valueType": str
                },
                "order": {
                    "type": str,
                    "price": int,
                    "volume": int,
                    "shortSellingAllowed": bool,
                    "validDays": int,
                    "priceType": str,
                    "priceDecimalPrecision": 0
                },
                "editable": bool,
                "deletable": bool
            }]
        """
        return self.__call(HttpMethod.GET, Route.STOP_LOSS_PATH.value)

    def delete_stop_loss_order(self, account_id: str, stop_loss_id: str):
        """delete a stop loss order

        Args:

            stop_loss_id: The id of the stop loss order to delete.

            account_id: A valid account id.

        Returns:
            Nothing
        """

        return self.__call(
            HttpMethod.DELETE,
            Route.ORDER_DELETE_STOP_LOSS_PATH.value.format(
                account_id,
                stop_loss_id,
            ),
        )

    def delete_order(self, account_id: str, order_id: str):
        """Delete an existing order

        Returns:

            {
                messages: str,
                orderId: str,
                parameters: List[str],
                orderRequestStatus: str
            }
        """
        return self.__call(
            HttpMethod.POST,
            Route.ORDER_DELETE_PATH.value,
            {"accountId": account_id, "orderId": order_id},
        )

    def get_monthly_savings_by_account_id(self, account_id: str):
        """Get monthly savings at avanza for specific account

        Returns:

            {
                'monthlySavings': [{
                    'account': {
                        'id': str,
                        'name': str,
                        'type': str
                    },
                    'amount': float,
                    'cash': {'amount': float, 'percent': float},
                    'externalAccount': {
                        'accountNumber': str,
                        'bankName': str,
                        'clearingNumber': str
                    },
                    'fundDistributions': [{
                        'amount': float,
                        'orderbook': {
                            'buyable': bool,
                            'id': str,
                            'name': str
                        },
                        'percent': float
                    },
                    'id': str,
                    'name': str,
                    'purchaseDay': int,
                    'status': str,
                    'transferDay': int
                }],
                'totalAmount': float
            }
        """

        return self.__call(
            HttpMethod.GET, Route.MONTHLY_SAVINGS_PATH.value.format(account_id)
        )

    def get_all_monthly_savings(self):
        """Get your monthly savings at Avanza

        Returns:

            {
                'monthlySavings': [{
                    'account': {
                        'id': str,
                        'name': str,
                        'type': str
                    },
                    'amount': float,
                    'cash': {'amount': float, 'percent': float},
                    'externalAccount': {
                        'accountNumber': str,
                        'bankName': str,
                        'clearingNumber': str
                    },
                    'fundDistributions': [{
                        'amount': float,
                        'orderbook': {
                            'buyable': bool,
                            'id': str,
                            'name': str
                        },
                        'percent': float
                    },
                    'id': str,
                    'name': str,
                    'purchaseDay': int,
                    'status': str,
                    'transferDay': int
                }],
                'totalAmount': float
            }
        """

        return self.__call(HttpMethod.GET, Route.MONTHLY_SAVINGS_PATH.value.format(""))

    def pause_monthly_saving(self, account_id: str, monthly_savings_id: str):
        """Pause an active monthly saving

        Returns:
            'OK'

        """

        return self.__call(
            HttpMethod.PUT,
            Route.MONTHLY_SAVINGS_PAUSE_PATH.value.format(
                account_id, monthly_savings_id
            ),
        )

    def resume_monthly_saving(self, account_id: str, monthly_savings_id: str):
        """Resume a paused monthly saving

        Returns:
            'OK'

        """

        return self.__call(
            HttpMethod.PUT,
            Route.MONTHLY_SAVINGS_RESUME_PATH.value.format(
                account_id, monthly_savings_id
            ),
        )

    def delete_monthly_saving(self, account_id: str, monthly_savings_id: str) -> None:
        """Deletes a monthly saving

        Returns:
            None

        """

        return self.__call(
            HttpMethod.DELETE,
            Route.MONTHLY_SAVINGS_REMOVE_PATH.value.format(
                account_id, monthly_savings_id
            ),
        )

    def create_monthly_saving(
        self,
        account_id: str,
        amount: int,
        transfer_day_of_month: int,
        purchase_day_of_month: int,
        clearing_and_account_number: str,
        fund_distribution: Dict[str, int],
    ):
        """Create a monthly saving at Avanza

        Args:

            account_id: The Avanza account to which the withdrawn money should be transferred to

            amount: minimum amount 100 (SEK)
                the amount that should be withdrawn from the external account every month

            transfer_day_of_month: valid range (1-31)
                when the money should be withdrawn from the external account

            purchase_day_of_month: valid range (1-31)
                when the funds should be purchased,
                must occur after the transfer_day_of_month

            clearing_and_account_number: The external account from which the money for the monthly savings should be withdrawn from,
                has to be formatted as follows 'XXXX-XXXXXXXXX'

            fund_distrubution: the percentage distribution of the funds
                The key is the funds id and the value is the distribution of the amount in a whole percentage
                The sum of the percentages has to total 100

                Examples:
                    {'41567': 100}
                    {'41567': 50, '878733': 50}
                    {'41567': 25, '878733': 75}

        Returns:

            {
                'monthlySavingId': str,
                'status': str
            }

            monthlySavingId has the following format: 'XX^XXXXXXXXXXXXX^XXXXXX'
            status should have the value 'ACCEPTED' if the monthly saving was created successfully
        """

        if not 1 <= transfer_day_of_month <= 31:
            raise ValueError(
                "transfer_day_of_month is outside the valid range of (1-31)"
            )

        if not 1 <= purchase_day_of_month <= 31:
            raise ValueError(
                "purchase_day_of_month is outside the valid range of (1-31)"
            )

        if transfer_day_of_month >= purchase_day_of_month:
            raise ValueError(
                "transfer_day_of_month must occur before purchase_day_of_month"
            )

        if len(fund_distribution) == 0:
            raise ValueError("No founds were specified in the fund_distribution")

        if sum(fund_distribution.values()) != 100:
            raise ValueError("The fund_distribution values must total 100")

        return self.__call(
            HttpMethod.POST,
            Route.MONTHLY_SAVINGS_CREATE_PATH.value.format(account_id),
            {
                "amount": amount,
                "autogiro": {
                    "dayOfMonth": transfer_day_of_month,
                    "externalClearingAndAccount": clearing_and_account_number,
                },
                "fundDistribution": {
                    "dayOfMonth": purchase_day_of_month,
                    "fundDistributions": fund_distribution,
                },
            },
        )

    def get_transactions_details(
        self,
        transaction_details_types: Optional[Sequence[TransactionsDetailsType]] = [],
        transactions_from: Optional[date] = None,
        transactions_to: Optional[date] = None,
        isin: Optional[str] = None,
        max_elements: Optional[int] = 1000,
    ) -> Transactions:
        """Get transactions, optionally apply criteria.

        Args:

            transaction_types: One or more transaction types.

            transactions_from: Fetch transactions from this date.

            transactions_to: Fetch transactions to this date.

            isin: Only fetch transactions for specified isin.

            max_elements: Limit result to N transactions.
        """
        options = {}
        options["maxElements"] = max_elements

        if transaction_details_types:
            options["transactionTypes"] = ",".join(
                [type.value for type in transaction_details_types]
            )
        if transactions_from:
            options["from"] = transactions_from.isoformat()
        if transactions_to:
            options["to"] = transactions_to.isoformat()
        if isin:
            options["isin"] = isin

        return self.__call(
            HttpMethod.GET, Route.TRANSACTIONS_DETAILS_PATH.value, options
        )

    def get_note_as_pdf(self, url_parameter_id: str, note_id: str):
        return self.__call(
            HttpMethod.GET,
            Route.NOTE_PATH.value.format(url_parameter_id, note_id),
            return_content=True,
        )

    def set_price_alert(
        self,
        order_book_id: str,
        price: float,
        valid_until: date,
        notification: bool = True,
        email: bool = False,
        sms: bool = False,
    ):
        """
        Sets a price alert for the specified orderbook and returns all the existing alerts.

        Returns:

            [
                {
                    'alertId': str,
                    'accountId': str,
                    'price': float,
                    'validUntil': str,
                    'direction': str,
                    'email': bool,
                    'notification': bool,
                    'sms': bool,
                }
            ]
        """

        return self.__call(
            HttpMethod.POST,
            Route.PRICE_ALERT_PATH.value.format(order_book_id),
            {
                "price": price,
                "validUntil": valid_until.isoformat(),
                "notification": notification,
                "email": email,
                "sms": sms,
            },
        )

    def get_price_alert(self, order_book_id: str) -> List[PriceAlert]:
        """Gets all the price alerts for the specified orderbook"""

        return self.__call(
            HttpMethod.GET,
            Route.PRICE_ALERT_PATH.value.format(order_book_id),
        )

    def delete_price_alert(self, order_book_id: str, alert_id: str):
        """
        Deletes a price alert from the specified orderbook and returns the remaining alerts.

        Returns:

            [
                {
                    'alertId': str,
                    'accountId': str,
                    'price': float,
                    'validUntil': str,
                    'direction': str,
                    'email': bool,
                    'notification': bool,
                    'sms': bool,
                }
            ]
        """
        return self.__call(
            HttpMethod.DELETE,
            Route.PRICE_ALERT_PATH.value.format(order_book_id, alert_id)
            + f"/{alert_id}",
        )

    def get_offers(self) -> List[Offer]:
        """Return current offers"""

        return self.__call(HttpMethod.GET, Route.CURRENT_OFFERS_PATH.value)
