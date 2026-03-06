import os
from typing import Literal
from urllib.parse import quote

import httpx
import redis
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from redis.exceptions import RedisError

app = FastAPI()

NSE_BASE_URL = "https://www.nseindia.com"
NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/option-chain",
}
NSE_CLIENT = httpx.Client(
    base_url=NSE_BASE_URL,
    headers=NSE_HEADERS,
    timeout=15.0,
    follow_redirects=True,
)

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
REDIS_CLIENT = redis.Redis.from_url(REDIS_URL, decode_responses=True)


class OptionLeg(BaseModel):
    model_config = ConfigDict(extra="allow")

    strikePrice: int | None = None
    expiryDate: str | None = None
    underlying: str | None = None
    identifier: str | None = None
    openInterest: int | None = None
    changeinOpenInterest: int | None = None
    pchangeinOpenInterest: float | None = None
    totalTradedVolume: int | None = None
    impliedVolatility: float | None = None
    lastPrice: float | None = None
    change: float | None = None
    totalBuyQuantity: int | None = None
    totalSellQuantity: int | None = None
    buyPrice1: float | None = None
    buyQuantity1: int | None = None
    sellPrice1: float | None = None
    sellQuantity1: int | None = None
    underlyingValue: float | None = None
    optionType: str | None = None
    pchange: float | None = None


class OiSideData(BaseModel):
    call: int
    put: int


class AtmData(BaseModel):
    strike: int
    call: OptionLeg
    put: OptionLeg


class ItmData(BaseModel):
    call: list[OptionLeg]
    put: list[OptionLeg]


class OiResponse(BaseModel):
    source: Literal["NSE"]
    symbol: Literal["NIFTY"]
    expiry: str
    oi: OiSideData
    oi_change: OiSideData
    atm: AtmData
    itms: ItmData


def _prime_nse_session() -> None:
    NSE_CLIENT.get("/")
    NSE_CLIENT.get("/option-chain")


def _prime_quote_context(symbol: str) -> None:
    _prime_nse_session()
    encoded_symbol = quote(symbol, safe="")
    NSE_CLIENT.get("/get-quotes/derivatives", params={"symbol": symbol})
    NSE_CLIENT.get(f"/get-quote/derivatives/{encoded_symbol}/{encoded_symbol}")


def _fetch_quote_api(symbol: str, function_name: str, params_value: str | None = None) -> dict:
    request_params = {"functionName": function_name, "symbol": symbol}
    if params_value is not None:
        request_params["params"] = params_value

    try:
        response = NSE_CLIENT.get("/api/NextApi/apiClient/GetQuoteApi", params=request_params)
        if response.status_code in {401, 403}:
            _prime_quote_context(symbol)
            response = NSE_CLIENT.get("/api/NextApi/apiClient/GetQuoteApi", params=request_params)

        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=502,
                detail=f"Unexpected NSE payload shape for {function_name} ({symbol})",
            )
        return payload
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Unable to fetch NSE OI data for {symbol}: {exc}",
        ) from exc


def _fetch_nse_option_chain(symbol: str, expiry: str | None) -> tuple[dict, str, list[str]]:
    _prime_quote_context(symbol)
    dropdown_payload = _fetch_quote_api(symbol, "getOptionChainDropdown")
    expiry_dates = dropdown_payload.get("expiryDates") or []

    if not expiry_dates:
        raise HTTPException(
            status_code=404,
            detail=f"No expiries available on NSE for symbol={symbol}",
        )

    selected_expiry = expiry or expiry_dates[0]
    if selected_expiry not in expiry_dates:
        raise HTTPException(
            status_code=404,
            detail=f"Invalid expiry for {symbol}. Available expiries start with: {expiry_dates[:5]}",
        )

    chain_payload = _fetch_quote_api(
        symbol,
        "getOptionChainData",
        params_value=f"expiryDate={selected_expiry}",
    )
    return chain_payload, selected_expiry, expiry_dates


@app.get("/")
def read_root():
    return {"code": "200", "status": "Pass"}


@app.get("/health")
def health_check():
    return {"health": "jordar", "code": "200"}


@app.get("/redis/example")
def redis_example(
    key: str = Query("demo:key", min_length=1),
    value: str = Query("hello-redis"),
    ttl_seconds: int = Query(60, ge=1, le=86400),
):
    try:
        REDIS_CLIENT.setex(key, ttl_seconds, value)
        cached_value = REDIS_CLIENT.get(key)
        ttl_left = REDIS_CLIENT.ttl(key)
    except RedisError as exc:
        raise HTTPException(status_code=502, detail=f"Redis error: {exc}") from exc

    return {
        "redis_url": REDIS_URL,
        "key": key,
        "value_written": value,
        "value_read": cached_value,
        "ttl_seconds_left": ttl_left,
    }


@app.get("/oi", response_model=OiResponse, tags=["OI"])
def get_oi(
    expiry: str | None = Query(
        None,
        description="Optional expiry like 10-Mar-2026; defaults to nearest expiry",
    ),
    itm_count: int = Query(
        5,
        ge=1,
        le=20,
        description="Number of ITM strikes to return on each side",
    ),
):
    raw_data, selected_expiry, _ = _fetch_nse_option_chain("NIFTY", expiry)
    chain_rows = raw_data.get("data") or []

    if not chain_rows:
        raise HTTPException(
            status_code=502,
            detail=(
                "NSE payload has no option-chain rows for symbol=NIFTY "
                f"and expiry={selected_expiry}"
            ),
        )
    call_oi = sum(int(row.get("CE", {}).get("openInterest", 0) or 0) for row in chain_rows)
    put_oi = sum(int(row.get("PE", {}).get("openInterest", 0) or 0) for row in chain_rows)
    call_oi_change = sum(
        int(row.get("CE", {}).get("changeinOpenInterest", 0) or 0) for row in chain_rows
    )
    put_oi_change = sum(
        int(row.get("PE", {}).get("changeinOpenInterest", 0) or 0) for row in chain_rows
    )

    underlying_value = float(raw_data.get("underlyingValue") or 0)
    strike_rows = []
    for row in chain_rows:
        strike_price = row.get("strikePrice")
        if strike_price is None:
            continue
        strike_rows.append(
            {
                "strike": float(strike_price),
                "ce": row.get("CE", {}),
                "pe": row.get("PE", {}),
            }
        )

    if not strike_rows or not underlying_value:
        raise HTTPException(
            status_code=502,
            detail="Unable to derive ATM/ITM from NSE payload for NIFTY",
        )

    atm_row = min(strike_rows, key=lambda item: abs(item["strike"] - underlying_value))
    ce_itm_rows = sorted(
        [item for item in strike_rows if item["strike"] < atm_row["strike"]],
        key=lambda item: item["strike"],
        reverse=True,
    )[:itm_count]
    pe_itm_rows = sorted(
        [item for item in strike_rows if item["strike"] > atm_row["strike"]],
        key=lambda item: item["strike"],
    )[:itm_count]

    def _full_leg_snapshot(strike: float, leg: dict) -> dict:
        leg_payload = dict(leg) if isinstance(leg, dict) else {}
        if "strikePrice" not in leg_payload:
            leg_payload["strikePrice"] = int(strike)
        return leg_payload

    return {
        "source": "NSE",
        "symbol": "NIFTY",
        "expiry": selected_expiry,
        "oi": {"call": call_oi, "put": put_oi},
        "oi_change": {"call": call_oi_change, "put": put_oi_change},
        "atm": {
            "strike": int(atm_row["strike"]),
            "call": _full_leg_snapshot(atm_row["strike"], atm_row["ce"]),
            "put": _full_leg_snapshot(atm_row["strike"], atm_row["pe"]),
        },
        "itms": {
            "call": [_full_leg_snapshot(item["strike"], item["ce"]) for item in ce_itm_rows],
            "put": [_full_leg_snapshot(item["strike"], item["pe"]) for item in pe_itm_rows],
        },
    }
