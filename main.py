import requests
import time
import hmac
import hashlib
import pandas as pd
from datetime import datetime
import pytz
import logging
from dotenv import load_dotenv
import os

# Load environment variables
load_dotenv()

API_KEY = os.getenv("BINANCE_API_KEY")
API_SECRET = os.getenv("BINANCE_API_SECRET")
SYMBOL = "BTCUSDT"
QUANTITY = 0.001  # Adjust based on your balance
TEST_MODE = True  # SET TO False ONLY WHEN READY TO TRADE LIVE

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s | %(levelname)s | %(message)s',
    datefmt='%H:%M:%S'
)

BASE_URL = "https://api.binance.com"


# === 1. Fetch Candles ===
def fetch_klines(symbol, interval, limit=100):
    url = f"{BASE_URL}/api/v3/klines"
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    resp = requests.get(url, params=params)
    if resp.status_code != 200:
        raise Exception(f"Kline error: {resp.text}")
    data = resp.json()
    df = pd.DataFrame(data, columns=[
        "open_time", "open", "high", "low", "close", "volume",
        "close_time", "quote_volume", "trades", "taker_base", "taker_quote", "ignore"
    ])
    df["open_time"] = pd.to_datetime(df["open_time"], unit="ms")
    df[["open", "high", "low", "close", "volume"]] = df[["open", "high", "low", "close", "volume"]].astype(float)
    return df


# === 2. Signed Request (for orders) ===
def signed_request(method, endpoint, params):
    params["timestamp"] = int(time.time() * 1000)
    query = "&".join([f"{k}={v}" for k, v in sorted(params.items())])
    signature = hmac.new(API_SECRET.encode(), query.encode(), hashlib.sha256).hexdigest()
    params["signature"] = signature
    url = BASE_URL + endpoint
    headers = {"X-MBX-APIKEY": API_KEY}
    resp = requests.request(method, url, params=params, headers=headers)
    if resp.status_code != 200:
        raise Exception(f"Order error: {resp.text}")
    return resp.json()


# === 3. Check Trading Window (13:00–16:00 UTC) ===
def is_trading_window():
    now = datetime.now(pytz.utc)
    return 13 <= now.hour < 16


# === 4. 4H Trend: Higher Highs/Lows + Above EMA200 ===
def is_bullish_trend_4h(df):
    df["ema200"] = df["close"].ewm(span=200, adjust=False).mean()
    recent = df.tail(5)
    hh = (recent["high"].diff() > 0).sum() >= 3
    hl = (recent["low"].diff() > 0).sum() >= 3
    above_ema = recent["close"].iloc[-1] > df["ema200"].iloc[-1]
    return hh and hl and above_ema


# === 5. 1H Momentum: Above EMA50/200 + Volume Up ===
def has_momentum_1h(df):
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["ema200"] = df["close"].ewm(span=200, adjust=False).mean()
    recent = df.tail(1).iloc[0]
    volume_rising = df["volume"].tail(3).diff().mean() > 0
    return (recent["close"] > recent["ema50"] > recent["ema200"]) and volume_rising


# === 6. 15M Entry: Bullish Engulfing or Hammer ===
def entry_signal_15m(df):
    if len(df) < 2: return False
    prev, curr = df.iloc[-2], df.iloc[-1]
    # Bullish Engulfing
    engulfing = (curr["close"] > curr["open"] > prev["close"] > prev["open"]) and (curr["open"] < prev["close"])
    # Hammer
    body = abs(curr["close"] - curr["open"])
    lower_wick = min(curr["open"], curr["close"]) - curr["low"]
    upper_wick = curr["high"] - max(curr["open"], curr["close"])
    hammer = (lower_wick > 2 * body) and (upper_wick < body) and (curr["close"] > curr["open"])
    return engulfing or hammer


# === 7. Get Current Price ===
def get_current_price():
    url = f"{BASE_URL}/api/v3/ticker/price"
    resp = requests.get(url, params={"symbol": SYMBOL})
    return float(resp.json()["price"])


# === 8. Place OCO Order (SL + TP) ===
def place_oco_order(entry_price, stop_price, limit_price, quantity):
    params = {
        "symbol": SYMBOL,
        "side": "SELL",
        "quantity": f"{quantity:.6f}".rstrip("0").rstrip("."),
        "price": f"{limit_price:.2f}",
        "stopPrice": f"{stop_price:.2f}",
        "stopLimitPrice": f"{stop_price * 0.995:.2f}",  # 0.5% below stop for limit
        "stopLimitTimeInForce": "GTC"
    }
    if TEST_MODE:
        logging.info(f"TEST OCO: SL={stop_price}, TP={limit_price}")
        return {"orderId": "TEST123"}
    else:
        return signed_request("POST", "/api/v3/order/oco", params)


# === 9. Main Trading Logic ===
def run_strategy():
    if not is_trading_window():
        logging.info("Outside 13:00–16:00 UTC. Waiting...")
        return

    try:
        df_4h = fetch_klines(SYMBOL, "4h", 205)
        df_1h = fetch_klines(SYMBOL, "1h", 205)
        df_15m = fetch_klines(SYMBOL, "15m", 55)

        if not is_bullish_trend_4h(df_4h):
            logging.info("No 4H bullish trend.")
            return
        if not has_momentum_1h(df_1h):
            logging.info("No 1H momentum.")
            return
        if not entry_signal_15m(df_15m):
            logging.info("No 15M entry signal.")
            return

        # === ENTRY: Market Buy ===
        entry_price = get_current_price()
        stop_loss = df_15m["low"].tail(3).min() * 0.995  # Below recent low
        take_profit = entry_price + 2 * (entry_price - stop_loss)  # 2:1 RR

        logging.info(f"ENTRY SIGNAL! Buying at {entry_price:.2f}")
        logging.info(f"SL: {stop_loss:.2f} | TP: {take_profit:.2f}")

        # === PLACE MARKET BUY ===
        buy_params = {
            "symbol": SYMBOL,
            "side": "BUY",
            "type": "MARKET",
            "quantity": f"{QUANTITY:.6f}".rstrip("0").rstrip(".")
        }
        if TEST_MODE:
            logging.info("TEST MODE: Market BUY executed.")
        else:
            signed_request("POST", "/api/v3/order", buy_params)
            logging.info("LIVE: Market BUY executed.")

        # === PLACE OCO (SL + TP) ===
        place_oco_order(entry_price, stop_loss, take_profit, QUANTITY)

    except Exception as e:
        logging.error(f"Error: {e}")


# === 10. Run Every 15 Minutes ===
if __name__ == "__main__":
    logging.info("BTCUSDT Strategy Bot Started (Test Mode: ON)" if TEST_MODE else "LIVE TRADING ACTIVE!")
    while True:
        run_strategy()
        logging.info("Sleeping 15 min...")
        time.sleep(900)  # 15 minutes
