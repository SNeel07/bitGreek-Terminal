import logging
import time
import requests
from datetime import datetime
from typing import Optional
from pathlib import Path
from urllib.parse import quote

# 1. Define the safe user directory for logs and downloads
user_dir = Path.home() / ".nse_terminal"
user_dir.mkdir(parents=True, exist_ok=True)
log_path = user_dir / "fetcher.log"

# 2. Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler(str(log_path))]
)
logger = logging.getLogger("NSE_Fetcher")


class NSEDataFetcher:
    """
    Singleton class to manage a persistent connection to the NSE servers.
    """
    _instance = None
    session = None
    headers = None
    _prev_close_cache = {}

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(NSEDataFetcher, cls).__new__(cls)
            logger.info("Initializing persistent NSE Session via Requests...")

            cls.session = requests.Session()

            # Stronger browser-like headers (inspired by real Chrome traffic)
            cls.headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://www.nseindia.com/option-chain",
                "sec-ch-ua": '"Chromium";v="158", "Not.A/Brand";v="24", "Google Chrome";v="158"',
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"',
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
            }
        return cls._instance

    def _get_cookies(self):
        """Stronger warm-up to obtain valid anti-bot cookies."""
        try:
            # Hit a couple of pages that set the important cookies
            self.session.get("https://www.nseindia.com", headers=self.headers, timeout=5)
            self.session.get("https://www.nseindia.com/option-chain", headers=self.headers, timeout=5)
        except Exception as e:
            logger.error(f"Failed to fetch initial cookies: {e}")

    def get_option_chain(self, symbol: str = "NIFTY", target_expiry: str = None, retries: int = 3) -> Optional[dict]:
        """
        Fetches the option chain dynamically using the v3 endpoint and specific expiry.
        Properly URL-encodes symbols containing special characters (e.g. M&M).

        The returned payload carries records["selectedExpiry"]: the expiry this
        data was actually requested for. Callers must use it (not their own
        current state) to label the rows.
        """
        encoded_symbol = quote(symbol, safe="")   # Critical fix for M&M, L&T, etc.

        for attempt in range(retries):
            try:
                logger.info(f"Fetching Option Chain for {symbol} (Attempt {attempt + 1}/{retries})...")
                self._get_cookies()

                # 1. Fetch Contract Info
                info_url = f"https://www.nseindia.com/api/option-chain-contract-info?symbol={encoded_symbol}"
                expiries = []
                info_response = self.session.get(info_url, headers=self.headers, timeout=6)

                if info_response.status_code == 200:
                    expiries = info_response.json().get("expiryDates", [])
                else:
                    logger.warning(
                        f"Contract info failed for {symbol}. Status Code: {info_response.status_code}"
                    )

                # 2. Determine which expiry to fetch (local var: no state leaks between retries)
                expiry = target_expiry or (expiries[0] if expiries else None)

                if not expiry:
                    logger.warning(f"No expiry available for {symbol}: none requested and contract-info returned none.")
                else:
                    # If contract-info failed but an expiry was requested, still publish it
                    # as the only known expiry so the store does not discard the chain.
                    if not expiries:
                        expiries = [expiry]

                    logger.info(f"Target Expiry Selected: {expiry}")

                    # 3. Fetch the exact v3 data
                    symbol_type = "Indices" if symbol in ("NIFTY", "BANKNIFTY") else "Equities"
                    chain_url = (
                        f"https://www.nseindia.com/api/option-chain-v3"
                        f"?type={symbol_type}&symbol={encoded_symbol}&expiry={quote(str(expiry), safe='')}"
                    )
                    chain_response = self.session.get(chain_url, headers=self.headers, timeout=8)

                    if chain_response.status_code == 200:
                        data = chain_response.json()

                        if "records" not in data or not isinstance(data["records"], dict):
                            data["records"] = {}
                        data["records"]["expiryDates"] = expiries
                        data["records"]["selectedExpiry"] = expiry
                        data["records"]["previousClose"] = self.get_previous_close(symbol)

                        return data
                    else:
                        logger.warning(
                            f"Failed to fetch chain for {symbol} ({expiry}). "
                            f"Status Code: {chain_response.status_code}"
                        )

            except requests.exceptions.JSONDecodeError:
                logger.error("JSONDecodeError: Server returned non-JSON data (possibly blocked).")
            except Exception as e:
                logger.error(f"Network or parsing error during fetch: {e}")

            # Exponential backoff (no pointless sleep after the final attempt)
            if attempt < retries - 1:
                time.sleep(2 ** (attempt + 1))

        logger.error(f"Failed to fetch Option Chain for {symbol} after {retries} attempts.")
        return None

    def fetch_trading_holidays(self) -> Optional[set]:
        """
        Fetches and parses the live holiday list from NSE.
        Returns a set of 'YYYY-MM-DD' strings, or None if the fetch FAILED
        (so the caller can tell failure apart from a genuinely empty list and retry).
        """
        url = "https://www.nseindia.com/api/holiday-master?type=trading"

        try:
            self._get_cookies()
            response = self.session.get(url, headers=self.headers, timeout=5)
            if response.status_code != 200:
                logger.warning(f"Holiday fetch failed. Status Code: {response.status_code}")
                return None

            data = response.json()
            holiday_list = data.get("CM", []) if isinstance(data, dict) else data

            holidays = set()
            for item in holiday_list:
                raw_date = item.get("tradingDate")
                if raw_date:
                    try:
                        holidays.add(datetime.strptime(raw_date, "%d-%b-%Y").strftime("%Y-%m-%d"))
                    except ValueError:
                        continue
            return holidays
        except Exception as e:
            logger.error(f"Failed to fetch trading holidays: {e}")
            return None

    def fetch_fo_symbols(self) -> Optional[list]:
        """
        Fetches the dynamic list of F&O symbols from NSE (NIFTY and BANKNIFTY pinned first).
        Returns None if the fetch FAILED, so the caller can retry.
        """
        url = "https://www.nseindia.com/api/master-quote"

        try:
            self._get_cookies()
            response = self.session.get(url, headers=self.headers, timeout=5)
            if response.status_code != 200:
                logger.warning(f"F&O symbol fetch failed. Status Code: {response.status_code}")
                return None

            data = response.json()
            if not isinstance(data, list) or not data:
                logger.warning("F&O symbol fetch returned an unexpected payload.")
                return None

            symbols = ["NIFTY", "BANKNIFTY"]
            for sym in data:
                if sym not in symbols:
                    symbols.append(sym)
            return symbols
        except Exception as e:
            logger.error(f"Failed to fetch dynamic symbols: {e}")
            return None

    def get_previous_close(self, symbol: str) -> float:
        """
        Fetches and caches the previous trading day's close.
        - Indices → /api/allIndices (still works)
        - Equities → tries quote-equity (most reliable remaining source)
        """
        if symbol in self._prev_close_cache:
            return self._prev_close_cache[symbol]

        try:
            self._get_cookies()

            if symbol in ("NIFTY", "BANKNIFTY"):
                # ----- Indices path (working) -----
                url = "https://www.nseindia.com/api/allIndices"
                resp = self.session.get(url, headers=self.headers, timeout=6)
                if resp.status_code == 200:
                    index_map = {"NIFTY 50": "NIFTY", "NIFTY BANK": "BANKNIFTY"}
                    for item in resp.json().get("data", []):
                        idx_name = item.get("indexSymbol") or item.get("index")
                        if idx_name in index_map:
                            prev = float(item.get("previousClose", 0.0) or 0.0)
                            if prev > 0:
                                self._prev_close_cache[index_map[idx_name]] = prev
            else:
                # Equities path: Yahoo Finance chart API (no Akamai blocks, cached once per symbol)
                encoded = quote(f"{symbol}.NS", safe="")
                url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range=1d&interval=1d"
                resp = requests.get(
                    url,
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=5,
                )
                if resp.status_code == 200:
                    meta = resp.json()["chart"]["result"][0]["meta"]
                    prev = float(meta.get("chartPreviousClose") or meta.get("previousClose") or 0.0)
                    if prev > 0:
                        self._prev_close_cache[symbol] = prev
                        return prev

                # Fallback: try the old bulk endpoint just in case it comes back
                bulk_url = "https://www.nseindia.com/api/equity-stockIndices?index=SECURITIES%20IN%20F%26O"
                bulk_resp = self.session.get(bulk_url, headers=self.headers, timeout=6)
                if bulk_resp.status_code == 200:
                    for item in bulk_resp.json().get("data", []):
                        sym = item.get("symbol")
                        prev = float(item.get("previousClose", 0.0) or 0.0)
                        if sym and prev > 0:
                            self._prev_close_cache[sym] = prev

        except Exception as e:
            logger.error(f"Failed to fetch previous close for {symbol}: {e}")

        return self._prev_close_cache.get(symbol, 0.0)