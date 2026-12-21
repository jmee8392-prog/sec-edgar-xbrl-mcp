import datetime
import gzip
import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
_CONCEPT_URL = (
    "https://data.sec.gov/api/xbrl/companyconcept/CIK{cik}/us-gaap/{tag}.json"
)
_REVENUE_TAGS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
)
_OCF_TAG = "NetCashProvidedByUsedInOperatingActivities"
_CAPEX_TAG = "PaymentsToAcquirePropertyPlantAndEquipment"
_TICKERS_TTL_SEC = 3600.0

_SEC_RATE_LOCK = threading.Lock()
_LAST_SEC_REQUEST_TS = 0.0
_TICKERS_CACHE_LOCK = threading.Lock()
_TICKERS_CACHE: tuple[float, dict[str, dict]] | None = None


def _acquire_global_sec_slot(
    min_interval_sec: float,
    sleep_fn: Callable[[float], Any] = time.sleep,
) -> None:
    global _LAST_SEC_REQUEST_TS
    if min_interval_sec <= 0:
        return
    with _SEC_RATE_LOCK:
        now = time.monotonic()
        if _LAST_SEC_REQUEST_TS > 0.0:
            elapsed = now - _LAST_SEC_REQUEST_TS
            wait = min_interval_sec - elapsed
            if wait > 0:
                sleep_fn(wait)
        _LAST_SEC_REQUEST_TS = time.monotonic()


def normalize_cik(raw_cik: str | int) -> str:
    if isinstance(raw_cik, bool) or not isinstance(raw_cik, (str, int)):
        raise ValueError("CIK must be a string or integer")

    text = str(raw_cik).strip()
    if text[:3].upper() == "CIK":
        text = text[3:].strip()

    if not text or len(text) > 10 or any(not ("0" <= ch <= "9") for ch in text):
        raise ValueError("CIK must contain 1 to 10 ASCII digits")

    value = int(text)
    if value < 1 or value > 9_999_999_999:
        raise ValueError("CIK out of range")
    return f"{value:010d}"


def _is_numeric_value(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def extract_latest_annual_usd(concept_json: dict) -> dict | None:
    if not isinstance(concept_json, dict):
        return None

    units = concept_json.get("units", {})
    if not isinstance(units, dict):
        return None
    rows = units.get("USD", [])
    if not isinstance(rows, list):
        return None

    by_end: dict[str, dict] = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        if item.get("form") not in {"10-K", "10-K/A"}:
            continue

        start_raw = item.get("start")
        end_raw = item.get("end")
        if not isinstance(start_raw, str) or not isinstance(end_raw, str):
            continue
        try:
            start_date = datetime.date.fromisoformat(start_raw)
            end_date = datetime.date.fromisoformat(end_raw)
        except ValueError:
            continue

        duration_days = (end_date - start_date).days
        if duration_days < 350 or duration_days > 380:
            continue

        val = item.get("val")
        if not _is_numeric_value(val):
            continue

        filed = item.get("filed") if isinstance(item.get("filed"), str) else ""
        existing = by_end.get(end_raw)
        if existing is None or filed > (existing.get("filed") or ""):
            by_end[end_raw] = {
                "val": val,
                "end": end_raw,
                "fy": item.get("fy"),
                "form": item.get("form"),
                "filed": item.get("filed"),
                "accn": item.get("accn"),
            }

    if not by_end:
        return None

    periods = sorted(by_end.values(), key=lambda row: row["end"])
    latest = periods[-1]

    yoy_pct = None
    if len(periods) >= 2:
        prior_val = periods[-2]["val"]
        if prior_val != 0:
            yoy_pct = round(
                ((latest["val"] - prior_val) / abs(prior_val)) * 100.0, 2
            )

    return {
        "val": latest["val"],
        "end": latest["end"],
        "fy": latest.get("fy"),
        "form": latest["form"],
        "filed": latest["filed"],
        "accn": latest.get("accn"),
        "yoy_pct": yoy_pct,
    }


def default_http_get(
    url: str, headers: dict[str, str], timeout: float = 15.0
) -> dict:
    request_headers = dict(headers)
    request_headers.setdefault("Accept-Encoding", "gzip")
    request = urllib.request.Request(url, headers=request_headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        encoding = response.headers.get("Content-Encoding", "")
        if "gzip" in encoding.lower():
            raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def _is_http_404(exc: BaseException) -> bool:
    for attr in ("code", "status_code", "status"):
        if getattr(exc, attr, None) == 404:
            return True
    return False


def _is_cik_like(raw: Any) -> bool:
    if isinstance(raw, bool):
        return False
    if isinstance(raw, int):
        return True
    if not isinstance(raw, str):
        return False
    text = raw.strip()
    if text[:3].upper() == "CIK":
        text = text[3:].strip()
    return bool(text) and all("0" <= ch <= "9" for ch in text)


def _ticker_map(payload: Any) -> dict[str, dict]:
    result: dict[str, dict] = {}
    if not isinstance(payload, dict):
        return result
    for entry in payload.values():
        if not isinstance(entry, dict):
            continue
        ticker = entry.get("ticker")
        if isinstance(ticker, str) and ticker.strip():
            result[ticker.strip().upper()] = entry
    return result


def _extract_recent_filings(
    submissions: dict, max_filings: int
) -> list[dict]:
    if max_filings <= 0:
        return []
    filings = submissions.get("filings", {})
    if not isinstance(filings, dict):
        return []
    recent = filings.get("recent", {})
    if not isinstance(recent, dict):
        return []

    forms = recent.get("form", [])
    dates = recent.get("filingDate", [])
    accessions = recent.get("accessionNumber", [])
    documents = recent.get("primaryDocument", [])
    if not all(
        isinstance(field, list) for field in (forms, dates, accessions, documents)
    ):
        return []

    count = min(len(forms), len(dates), len(accessions), len(documents))
    count = min(count, max_filings)
    return [
        {
            "form": forms[i],
            "filingDate": dates[i],
            "accessionNumber": accessions[i],
            "primaryDocument": documents[i],
        }
        for i in range(count)
    ]


def fetch_company_snapshots(
    identifiers: list[str],
    *,
    http_get: Callable[..., dict] | None = None,
    user_agent: str,
    min_interval_sec: float = 0.12,
    max_filings: int = 5,
    sleep_fn: Callable[[float], Any] = time.sleep,
) -> list[dict]:
    if (
        not isinstance(user_agent, str)
        or not user_agent.strip()
        or "@" not in user_agent
    ):
        raise ValueError("user_agent must be a non-empty string containing '@'")

    use_global_shared = http_get is None
    getter = http_get or default_http_get
    headers = {
        "User-Agent": user_agent,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    request_count = 0

    def get_json(url: str) -> dict:
        nonlocal request_count
        if use_global_shared:
            _acquire_global_sec_slot(min_interval_sec, sleep_fn)
        else:
            if request_count > 0:
                sleep_fn(min_interval_sec)
        request_count += 1
        return getter(url, headers)

    tickers_by_symbol: dict[str, dict] | None = None
    tickers_failed = False

    def resolve_ticker(raw: str) -> tuple[dict | None, bool]:
        global _TICKERS_CACHE
        nonlocal tickers_by_symbol, tickers_failed
        if tickers_by_symbol is None:
            if use_global_shared:
                with _TICKERS_CACHE_LOCK:
                    now = time.monotonic()
                    if _TICKERS_CACHE is not None and (now - _TICKERS_CACHE[0]) < _TICKERS_TTL_SEC:
                        tickers_by_symbol = _TICKERS_CACHE[1]
                    else:
                        try:
                            payload = get_json(_TICKERS_URL)
                            parsed_map = _ticker_map(payload)
                            _TICKERS_CACHE = (time.monotonic(), parsed_map)
                            tickers_by_symbol = parsed_map
                        except Exception:
                            tickers_failed = True
                            tickers_by_symbol = {}
            else:
                try:
                    payload = get_json(_TICKERS_URL)
                    tickers_by_symbol = _ticker_map(payload)
                except Exception:
                    tickers_failed = True
                    tickers_by_symbol = {}
        return tickers_by_symbol.get(raw.strip().upper()), tickers_failed

    results: list[dict] = []
    seen_ciks: set[str] = set()

    for raw in identifiers:
        ticker_entry: dict | None = None
        ticker_hint: str | None = None

        if _is_cik_like(raw):
            try:
                cik10 = normalize_cik(raw)
            except ValueError:
                results.append(
                    {"query": raw, "status": "NOT_FOUND", "billable": False}
                )
                continue
            ticker_hint = None
        else:
            if not isinstance(raw, str):
                results.append(
                    {"query": raw, "status": "NOT_FOUND", "billable": False}
                )
                continue
            ticker_entry, failed_tickers = resolve_ticker(raw)
            if ticker_entry is None:
                status = "UPSTREAM_ERROR" if failed_tickers else "NOT_FOUND"
                results.append(
                    {"query": raw, "status": status, "billable": False}
                )
                continue
            try:
                cik10 = normalize_cik(ticker_entry.get("cik_str"))
            except ValueError:
                results.append(
                    {"query": raw, "status": "NOT_FOUND", "billable": False}
                )
                continue
            raw_ticker = ticker_entry.get("ticker")
            ticker_hint = (
                raw_ticker.strip().upper() if isinstance(raw_ticker, str) else None
            )

        if cik10 in seen_ciks:
            continue
        seen_ciks.add(cik10)

        try:
            submissions = get_json(_SUBMISSIONS_URL.format(cik=cik10))
            if not isinstance(submissions, dict):
                raise ValueError("Invalid submissions payload")
        except Exception as exc:
            if _is_http_404(exc):
                results.append(
                    {"query": raw, "status": "NOT_FOUND", "billable": False}
                )
            else:
                results.append(
                    {"query": raw, "status": "UPSTREAM_ERROR", "billable": False}
                )
            continue

        recent_filings = _extract_recent_filings(submissions, max_filings)

        ticker = ticker_hint
        submitted_tickers = submissions.get("tickers")
        if isinstance(submitted_tickers, list) and submitted_tickers:
            first_ticker = submitted_tickers[0]
            if isinstance(first_ticker, str) and first_ticker.strip():
                ticker = first_ticker.strip().upper()
        if ticker is None and ticker_entry is not None:
            entry_ticker = ticker_entry.get("ticker")
            if isinstance(entry_ticker, str):
                ticker = entry_ticker.strip().upper()

        company_name = submissions.get("name")
        if not isinstance(company_name, str) or not company_name.strip():
            if ticker_entry is not None and isinstance(
                ticker_entry.get("title"), str
            ):
                company_name = ticker_entry["title"]
            else:
                company_name = None

        def fetch_concept(tag: str) -> dict | None:
            url = _CONCEPT_URL.format(cik=cik10, tag=tag)
            try:
                payload = get_json(url)
            except Exception:
                return None
            return extract_latest_annual_usd(payload)

        best_revenue: dict | None = None
        best_revenue_tag: str | None = None
        for tag in _REVENUE_TAGS:
            candidate = fetch_concept(tag)
            if candidate is None:
                continue
            if (
                best_revenue is None
                or candidate["end"] > best_revenue["end"]
            ):
                best_revenue = candidate
                best_revenue_tag = tag

        ocf = fetch_concept(_OCF_TAG)
        capex = fetch_concept(_CAPEX_TAG)
        annual_fcf_usd = None
        if (
            ocf is not None
            and capex is not None
            and ocf["end"] == capex["end"]
        ):
            annual_fcf_usd = ocf["val"] - capex["val"]

        results.append(
            {
                "query": raw,
                "status": "OK",
                "billable": True,
                "cik": cik10,
                "ticker": ticker,
                "company_name": company_name,
                "recent_filings": recent_filings,
                "annual_revenue_usd": (
                    best_revenue["val"] if best_revenue is not None else None
                ),
                "revenue_period_end": (
                    best_revenue["end"] if best_revenue is not None else None
                ),
                "revenue_tag_used": best_revenue_tag,
                "revenue_yoy_pct": (
                    best_revenue["yoy_pct"] if best_revenue is not None else None
                ),
                "annual_fcf_usd": annual_fcf_usd,
            }
        )

    return results
