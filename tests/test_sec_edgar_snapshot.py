import pytest

from src.sec_edgar_snapshot import (
    extract_latest_annual_usd,
    fetch_company_snapshots,
    normalize_cik,
)


def test_normalize_cik_valid_and_invalid():
    assert normalize_cik("320193") == "0000320193"
    assert normalize_cik(320193) == "0000320193"
    assert normalize_cik("0000320193") == "0000320193"
    assert normalize_cik("CIK0000320193") == "0000320193"
    assert normalize_cik("cik320193") == "0000320193"
    assert normalize_cik(" 0000789019 ") == "0000789019"

    for bad in ("0", 0, -1, "-5", "", "   ", "abc", "CIK0", "12345678901"):
        with pytest.raises(ValueError):
            normalize_cik(bad)


def test_extract_latest_annual_usd_filters_q4_footnotes_and_computes_restated_yoy():
    concept_json = {
        "units": {
            "USD": [
                # Prior fiscal year 2023 (restated later in 2024 10-K comparative column)
                {
                    "start": "2022-09-25",
                    "end": "2023-09-30",
                    "val": 383_285_000_000,
                    "accn": "0000320193-23-000106",
                    "fy": 2023,
                    "form": "10-K",
                    "filed": "2023-11-03",
                },
                {
                    "start": "2022-09-25",
                    "end": "2023-09-30",
                    "val": 385_000_000_000,
                    "accn": "0000320193-24-000123",
                    "fy": 2024,
                    "form": "10-K",
                    "filed": "2024-11-01",
                },
                # Latest full fiscal year 2024 (~364 days)
                {
                    "start": "2023-10-01",
                    "end": "2024-09-28",
                    "val": 391_035_000_000,
                    "accn": "0000320193-24-000123",
                    "fy": 2024,
                    "form": "10-K",
                    "filed": "2024-11-01",
                },
                # Trailing 90-day Q4 footnote row inside the SAME 10-K with SAME end & filed!
                # Must be rejected so it never overwrites the full-year figure.
                {
                    "start": "2024-06-30",
                    "end": "2024-09-28",
                    "val": 94_930_000_000,
                    "accn": "0000320193-24-000123",
                    "fy": 2024,
                    "form": "10-K",
                    "filed": "2024-11-01",
                },
                # 10-Q row must be ignored even if newer
                {
                    "start": "2024-09-29",
                    "end": "2024-12-28",
                    "val": 124_300_000_000,
                    "accn": "0000320193-25-000008",
                    "fy": 2025,
                    "form": "10-Q",
                    "filed": "2025-01-31",
                },
            ]
        }
    }

    latest = extract_latest_annual_usd(concept_json)
    assert latest is not None
    assert latest["val"] == 391_035_000_000
    assert latest["end"] == "2024-09-28"
    assert latest["form"] == "10-K"
    assert latest["filed"] == "2024-11-01"
    assert latest["accn"] == "0000320193-24-000123"
    expected_yoy = round(((391_035_000_000 - 385_000_000_000) / 385_000_000_000) * 100.0, 2)
    assert latest["yoy_pct"] == expected_yoy


def test_extract_latest_annual_usd_single_period_and_zero_prior():
    single = {
        "units": {
            "USD": [
                {
                    "start": "2023-01-01",
                    "end": "2023-12-31",
                    "val": 100_000,
                    "accn": "0001",
                    "fy": 2023,
                    "form": "10-K/A",
                    "filed": "2024-03-01",
                }
            ]
        }
    }
    res_single = extract_latest_annual_usd(single)
    assert res_single is not None
    assert res_single["val"] == 100_000
    assert res_single["yoy_pct"] is None

    zero_prior = {
        "units": {
            "USD": [
                {
                    "start": "2022-01-01",
                    "end": "2022-12-31",
                    "val": 0,
                    "accn": "0001",
                    "fy": 2022,
                    "form": "10-K",
                    "filed": "2023-02-01",
                },
                {
                    "start": "2023-01-01",
                    "end": "2023-12-31",
                    "val": 500,
                    "accn": "0002",
                    "fy": 2023,
                    "form": "10-K",
                    "filed": "2024-02-01",
                },
            ]
        }
    }
    res_zero = extract_latest_annual_usd(zero_prior)
    assert res_zero is not None
    assert res_zero["yoy_pct"] is None


def test_fetch_company_snapshots_validates_user_agent_before_http():
    calls = []

    def fail_if_called(url: str, headers: dict):
        calls.append(url)
        raise AssertionError("HTTP must not be called for invalid User-Agent")

    for bad_ua in ("", "   ", "MyApp/1.0"):
        with pytest.raises(ValueError):
            fetch_company_snapshots(["AAPL"], http_get=fail_if_called, user_agent=bad_ua)
    assert calls == []


def test_fetch_company_snapshots_dedup_pacing_multitag_fcf_and_unknown_ticker():
    requested_urls: list[str] = []
    sleeps: list[float] = []

    tickers_payload = {
        "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
        "1": {"cik_str": 789019, "ticker": "MSFT", "title": "MICROSOFT CORP"},
    }
    submissions_payload = {
        "cik": "0000320193",
        "name": "Apple Inc.",
        "tickers": ["AAPL"],
        "filings": {
            "recent": {
                "form": ["8-K", "10-K", "10-Q", "4"],
                "filingDate": ["2024-11-05", "2024-11-01", "2024-08-02", "2024-07-15"],
                "accessionNumber": ["0001-24-0001", "0001-24-0002", "0001-24-0003", "0001-24-0004"],
                "primaryDocument": ["d1.htm", "d2.htm", "d3.htm", "d4.htm"],
            }
        },
    }
    # Deliberately stale tag vs fresher Revenues tag
    stale_rev_concept = {
        "units": {
            "USD": [
                {
                    "start": "2022-09-25",
                    "end": "2023-09-30",
                    "val": 383_285_000_000,
                    "accn": "0001-23-0001",
                    "fy": 2023,
                    "form": "10-K",
                    "filed": "2023-11-03",
                }
            ]
        }
    }
    fresh_rev_concept = {
        "units": {
            "USD": [
                {
                    "start": "2022-09-25",
                    "end": "2023-09-30",
                    "val": 380_000_000_000,
                    "accn": "0001-23-0001",
                    "fy": 2023,
                    "form": "10-K",
                    "filed": "2023-11-03",
                },
                {
                    "start": "2023-10-01",
                    "end": "2024-09-28",
                    "val": 391_035_000_000,
                    "accn": "0001-24-0002",
                    "fy": 2024,
                    "form": "10-K",
                    "filed": "2024-11-01",
                },
            ]
        }
    }
    ocf_concept = {
        "units": {
            "USD": [
                {
                    "start": "2023-10-01",
                    "end": "2024-09-28",
                    "val": 118_254_000_000,
                    "accn": "0001-24-0002",
                    "fy": 2024,
                    "form": "10-K",
                    "filed": "2024-11-01",
                }
            ]
        }
    }
    capex_concept = {
        "units": {
            "USD": [
                {
                    "start": "2023-10-01",
                    "end": "2024-09-28",
                    "val": 9_447_000_000,
                    "accn": "0001-24-0002",
                    "fy": 2024,
                    "form": "10-K",
                    "filed": "2024-11-01",
                }
            ]
        }
    }

    responses = {
        "https://www.sec.gov/files/company_tickers.json": tickers_payload,
        "https://data.sec.gov/submissions/CIK0000320193.json": submissions_payload,
        "https://data.sec.gov/api/xbrl/companyconcept/CIK0000320193/us-gaap/RevenueFromContractWithCustomerExcludingAssessedTax.json": stale_rev_concept,
        "https://data.sec.gov/api/xbrl/companyconcept/CIK0000320193/us-gaap/Revenues.json": fresh_rev_concept,
        "https://data.sec.gov/api/xbrl/companyconcept/CIK0000320193/us-gaap/NetCashProvidedByUsedInOperatingActivities.json": ocf_concept,
        "https://data.sec.gov/api/xbrl/companyconcept/CIK0000320193/us-gaap/PaymentsToAcquirePropertyPlantAndEquipment.json": capex_concept,
    }

    class FakeHttpError(Exception):
        def __init__(self, status_code: int):
            self.status_code = status_code
            super().__init__(f"HTTP {status_code}")

    def fake_http_get(url: str, headers: dict):
        assert "User-Agent" in headers and "@" in headers["User-Agent"]
        assert "companyfacts" not in url
        requested_urls.append(url)
        if url.endswith("SalesRevenueNet.json"):
            raise FakeHttpError(404)
        if url not in responses:
            raise FakeHttpError(404)
        return responses[url]

    results = fetch_company_snapshots(
        ["aapl", "CIK320193", "ZZZZ_UNKNOWN"],
        http_get=fake_http_get,
        user_agent="SteadyEdgarTest/1.0 (ops@example.com)",
        min_interval_sec=0.12,
        max_filings=2,
        sleep_fn=sleeps.append,
    )

    assert len(results) == 2
    ok_item, unknown_item = results

    assert ok_item["status"] == "OK"
    assert ok_item["billable"] is True
    assert ok_item["cik"] == "0000320193"
    assert ok_item["ticker"] == "AAPL"
    assert ok_item["company_name"] == "Apple Inc."
    assert len(ok_item["recent_filings"]) == 2
    assert ok_item["annual_revenue_usd"] == 391_035_000_000
    assert ok_item["revenue_period_end"] == "2024-09-28"
    assert ok_item["revenue_tag_used"] == "Revenues"
    assert ok_item["revenue_yoy_pct"] == round(((391_035_000_000 - 380_000_000_000) / 380_000_000_000) * 100.0, 2)
    assert ok_item["annual_fcf_usd"] == 118_254_000_000 - 9_447_000_000

    assert unknown_item["query"] == "ZZZZ_UNKNOWN"
    assert unknown_item["status"] == "NOT_FOUND"
    assert unknown_item["billable"] is False

    # Deduplication & zero companyfacts checks
    assert requested_urls.count("https://www.sec.gov/files/company_tickers.json") == 1
    assert requested_urls.count("https://data.sec.gov/submissions/CIK0000320193.json") == 1
    assert all("companyfacts" not in u for u in requested_urls)
    # Pacing between consecutive requests (>= 0.12s)
    assert len(sleeps) == len(requested_urls) - 1
    assert all(s >= 0.12 for s in sleeps)


def test_global_rate_lock_and_shared_tickers_cache_across_concurrent_threads(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    import src.sec_edgar_snapshot as mod

    monkeypatch.setattr(mod, "_TICKERS_CACHE", None)
    monkeypatch.setattr(mod, "_LAST_SEC_REQUEST_TS", 0.0)

    call_times: list[float] = []
    ticker_fetches = 0
    count_lock = threading.Lock()

    def fake_default_get(url: str, headers: dict):
        nonlocal ticker_fetches
        with count_lock:
            call_times.append(mod.time.monotonic())
            if url == mod._TICKERS_URL:
                ticker_fetches += 1
        if url == mod._TICKERS_URL:
            return {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}
        if url.endswith("submissions/CIK0000320193.json"):
            return {"name": "Apple Inc.", "tickers": ["AAPL"], "filings": {"recent": {"form": [], "filingDate": [], "accessionNumber": [], "primaryDocument": []}}}
        return {"units": {"USD": []}}

    monkeypatch.setattr(mod, "default_http_get", fake_default_get)

    def worker(_idx: int):
        return mod.fetch_company_snapshots(
            ["AAPL"],
            user_agent="ConcurrentTest/1.0 (ops@example.com)",
            min_interval_sec=0.05,
        )

    with ThreadPoolExecutor(max_workers=5) as pool:
        batches = list(pool.map(worker, range(5)))

    assert all(len(b) == 1 and b[0]["status"] == "OK" for b in batches)
    # Cached company_tickers.json across all 5 concurrent callers
    assert ticker_fetches == 1
    # Global pacing across concurrent threads (>= ~0.045s between successive HTTP calls)
    deltas = [call_times[i] - call_times[i - 1] for i in range(1, len(call_times))]
    assert len(deltas) >= 5
    assert all(d >= 0.04 for d in deltas)
