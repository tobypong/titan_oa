"""FRED macroeconomic & banking time-series tool (keyless CSV default + optional JSON API)."""

from __future__ import annotations

import calendar
import csv
from datetime import date, timedelta
import io
import json
import re
import time
from typing import Any

import httpx

from research_agent.config import sanitize_data, sanitize_secrets
from research_agent.models import EvidenceItem, ToolResult
from research_agent.tools.base import BaseTool
from research_agent.tools.reliability import FaultInjector

FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
FRED_API_OBSERVATIONS_URL = "https://api.stlouisfed.org/fred/series/observations"
FRED_API_SERIES_URL = "https://api.stlouisfed.org/fred/series"
FRED_API_SEARCH_URL = "https://api.stlouisfed.org/fred/series/search"
FRED_SERIES_PAGE_BASE = "https://fred.stlouisfed.org/series"
DEFAULT_USER_AGENT = (
    "TitanBankingResearchAgent/1.0 "
    "(https://github.com/tobypong/titan_oa; research-assessment)"
)

FRED_SERIES_CATALOG: dict[str, dict[str, Any]] = {
    "UNRATE": {
        "title": "Unemployment Rate",
        "units": "Percent",
        "frequency": "Monthly",
        "aliases": [
            "unemployment rate",
            "us unemployment rate",
            "unemployment",
            "jobless rate",
            "civilian unemployment",
        ],
    },
    "U6RATE": {
        "title": "Total Unemployed, Plus All Persons Marginally Attached to the Labor Force, Plus Total Employed Part Time for Economic Reasons (U-6)",
        "units": "Percent",
        "frequency": "Monthly",
        "aliases": ["u6", "u-6", "u6 unemployment", "underemployment", "broad unemployment"],
    },
    "FEDFUNDS": {
        "title": "Federal Funds Effective Rate",
        "units": "Percent",
        "frequency": "Monthly",
        "aliases": [
            "federal funds rate",
            "fed funds rate",
            "fed funds",
            "policy rate",
            "federal reserve interest rate",
            "monetary policy rate",
        ],
    },
    "EFFR": {
        "title": "Effective Federal Funds Rate",
        "units": "Percent",
        "frequency": "Daily",
        "aliases": ["effr", "effective federal funds rate", "daily fed funds"],
    },
    "DFEDTARU": {
        "title": "Federal Funds Target Range - Upper Limit",
        "units": "Percent",
        "frequency": "Daily",
        "aliases": [
            "fed funds target",
            "target range upper",
            "fomc target rate",
            "federal funds target rate",
        ],
    },
    "T10Y2Y": {
        "title": "10-Year Treasury Constant Maturity Minus 2-Year Treasury Constant Maturity",
        "units": "Percent",
        "frequency": "Daily",
        "aliases": [
            "10y 2y",
            "10y-2y",
            "10 year 2 year",
            "yield curve",
            "yield curve inversion",
            "treasury yield spread",
            "term spread",
        ],
    },
    "T10Y3M": {
        "title": "10-Year Treasury Constant Maturity Minus 3-Month Treasury Constant Maturity",
        "units": "Percent",
        "frequency": "Daily",
        "aliases": [
            "10y 3m",
            "10y-3m",
            "10 year 3 month",
            "3 month 10 year spread",
            "recession yield curve spread",
        ],
    },
    "DGS10": {
        "title": "Market Yield on U.S. Treasury Securities at 10-Year Constant Maturity",
        "units": "Percent",
        "frequency": "Daily",
        "aliases": ["10 year treasury", "10-year treasury", "10y treasury yield", "10y yield"],
    },
    "DGS2": {
        "title": "Market Yield on U.S. Treasury Securities at 2-Year Constant Maturity",
        "units": "Percent",
        "frequency": "Daily",
        "aliases": ["2 year treasury", "2-year treasury", "2y treasury yield", "2y yield"],
    },
    "CPIAUCSL": {
        "title": "Consumer Price Index for All Urban Consumers: All Items in U.S. City Average",
        "units": "Index 1982-1984=100",
        "frequency": "Monthly",
        "aliases": ["cpi", "consumer price index", "inflation", "headline inflation", "us inflation"],
    },
    "CPILFESL": {
        "title": "Consumer Price Index for All Urban Consumers: All Items Less Food and Energy",
        "units": "Index 1982-1984=100",
        "frequency": "Monthly",
        "aliases": ["core cpi", "core inflation", "cpi less food and energy"],
    },
    "PCEPI": {
        "title": "Personal Consumption Expenditures: Chain-type Price Index",
        "units": "Index 2017=100",
        "frequency": "Monthly",
        "aliases": ["pce", "pce inflation", "personal consumption expenditures price index"],
    },
    "GDP": {
        "title": "Gross Domestic Product",
        "units": "Billions of Dollars",
        "frequency": "Quarterly",
        "aliases": ["gdp", "nominal gdp", "gross domestic product", "us gdp"],
    },
    "GDPC1": {
        "title": "Real Gross Domestic Product",
        "units": "Billions of Chained 2017 Dollars",
        "frequency": "Quarterly",
        "aliases": ["real gdp", "real gross domestic product", "economic growth"],
    },
    "WALCL": {
        "title": "Assets: Total Assets: Total Assets (Less Eliminations from Consolidation): Wednesday Level",
        "units": "Millions of U.S. Dollars",
        "frequency": "Weekly",
        "aliases": [
            "fed balance sheet",
            "federal reserve balance sheet",
            "federal reserve total assets",
            "fed assets",
            "quantitative easing balance sheet",
        ],
    },
    "USREC": {
        "title": "NBER based Recession Indicators for the United States from the Period following the Peak through the Trough",
        "units": "+1 or 0",
        "frequency": "Monthly",
        "aliases": ["recession indicator", "nber recession", "us recession", "recession"],
    },
    "M2SL": {
        "title": "M2 Money Stock",
        "units": "Billions of Dollars",
        "frequency": "Monthly",
        "aliases": ["m2", "m2 money supply", "money stock", "money supply"],
    },
    "PAYEMS": {
        "title": "All Employees, Total Nonfarm",
        "units": "Thousands of Persons",
        "frequency": "Monthly",
        "aliases": ["nonfarm payrolls", "payrolls", "total nonfarm employment", "us jobs"],
    },
    "BAMLH0A0HYM2": {
        "title": "ICE BofA US High Yield Index Option-Adjusted Spread",
        "units": "Percent",
        "frequency": "Daily",
        "aliases": [
            "high yield spread",
            "credit spread",
            "junk bond spread",
            "high yield oas",
            "corporate credit spread",
        ],
    },
    "MORTGAGE30US": {
        "title": "30-Year Fixed Rate Mortgage Average in the United States",
        "units": "Percent",
        "frequency": "Weekly",
        "aliases": ["mortgage rate", "30 year mortgage", "30-year fixed mortgage", "mortgage rates"],
    },
}

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _clean_date_str(raw_val: Any) -> str | None:
    if raw_val is None:
        return None
    cleaned = str(raw_val).strip()
    return cleaned if cleaned else None


def _validate_iso_date(date_str: str) -> date | None:
    if not _ISO_DATE_RE.match(date_str):
        return None
    try:
        return date.fromisoformat(date_str)
    except ValueError:
        return None


def _subtract_months(dt: date, months: int) -> date:
    year = dt.year
    month = dt.month - months
    while month <= 0:
        month += 12
        year -= 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _match_catalog_series(query: str) -> str | None:
    cleaned = " ".join((query or "").strip().lower().split())
    if not cleaned:
        return None

    upper_tokens = set(re.findall(r"\b[A-Z0-9]{3,16}\b", query.upper()))
    for sid in FRED_SERIES_CATALOG:
        if sid in upper_tokens:
            return sid

    query_tokens = set(_TOKEN_RE.findall(cleaned))
    best_sid: str | None = None
    best_score = 0.0

    for sid, meta in FRED_SERIES_CATALOG.items():
        score = 0.0
        title_lower = str(meta["title"]).lower()
        aliases = [str(a).lower() for a in meta.get("aliases", [])]

        for alias in aliases:
            if alias == cleaned:
                score = max(score, 100.0 + len(alias))
            elif alias in cleaned:
                score = max(score, 20.0 + len(alias.split()) * 4.0)
            else:
                alias_tokens = set(_TOKEN_RE.findall(alias))
                if alias_tokens and alias_tokens.issubset(query_tokens):
                    score = max(score, 15.0 + len(alias_tokens) * 3.0)
                else:
                    overlap = len(alias_tokens & query_tokens)
                    if overlap >= 2 or (overlap == 1 and len(alias_tokens) == 1):
                        score = max(score, overlap * 3.0)

        title_tokens = set(_TOKEN_RE.findall(title_lower))
        title_overlap = len(title_tokens & query_tokens)
        if title_overlap >= 2:
            score = max(score, title_overlap * 2.5)

        if score > best_score:
            best_score = score
            best_sid = sid

    return best_sid if best_score >= 3.0 else None


def _parse_retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        return float(raw.strip())
    except ValueError:
        return None


def _http_status_error(status_code: int, headers: httpx.Headers) -> tuple[str, dict[str, Any]]:
    payload: dict[str, Any] = {"status_code": status_code}
    retry_after = _parse_retry_after(headers)
    if retry_after is not None:
        payload["retry_after_s"] = retry_after
    if status_code == 429:
        return "http_429", payload
    if 500 <= status_code < 600:
        return "http_5xx", payload
    if status_code == 404:
        return "not_found", payload
    return "http_4xx", payload


def compute_fred_statistics(
    observations: list[tuple[str, float]],
    lookback_months: int = 24,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """Compute exact 1Y, lookback, and optional historical window stats from (YYYY-MM-DD, float) pairs."""
    if not observations:
        return {}

    ordered = sorted(observations, key=lambda item: item[0])
    latest_date, latest_value = ordered[-1]
    latest_dt = date.fromisoformat(latest_date)
    target_1y = latest_dt - timedelta(days=365)

    prior_1y_date: str | None = None
    prior_1y_value: float | None = None
    best_delta: int | None = None

    for obs_date, obs_val in ordered[:-1]:
        delta = abs((date.fromisoformat(obs_date) - target_1y).days)
        if best_delta is None or delta < best_delta:
            best_delta = delta
            prior_1y_date = obs_date
            prior_1y_value = obs_val

    if best_delta is None or best_delta > 60:
        prior_1y_date = None
        prior_1y_value = None

    yoy_abs_change: float | None = None
    yoy_pct_change: float | None = None
    if prior_1y_value is not None:
        yoy_abs_change = round(latest_value - prior_1y_value, 6)
        if prior_1y_value != 0:
            yoy_pct_change = round(((latest_value - prior_1y_value) / abs(prior_1y_value)) * 100.0, 4)

    cutoff_12m = latest_dt - timedelta(days=365)
    vals_12m = [val for d_str, val in ordered if date.fromisoformat(d_str) >= cutoff_12m]
    min_12m = min(vals_12m) if vals_12m else None
    max_12m = max(vals_12m) if vals_12m else None

    cutoff_lookback = _subtract_months(latest_dt, max(1, lookback_months))
    recent_observations = [
        {"date": d_str, "value": val}
        for d_str, val in ordered
        if date.fromisoformat(d_str) >= cutoff_lookback
    ]

    result: dict[str, Any] = {
        "latest_date": latest_date,
        "latest_value": latest_value,
        "prior_1y_date": prior_1y_date,
        "prior_1y_value": prior_1y_value,
        "yoy_abs_change": yoy_abs_change,
        "yoy_pct_change": yoy_pct_change,
        "min_12m": min_12m,
        "max_12m": max_12m,
        "observation_count_total": len(ordered),
        "recent_observations": recent_observations,
    }

    if start_date is not None or end_date is not None or lookback_months > 24:
        if start_date is not None or end_date is not None:
            window_obs = [
                (d_str, val)
                for d_str, val in ordered
                if (start_date is None or d_str >= start_date)
                and (end_date is None or d_str <= end_date)
            ]
        else:
            window_obs = [
                (d_str, val)
                for d_str, val in ordered
                if date.fromisoformat(d_str) >= cutoff_lookback
            ]

        if window_obs:
            w_start_date, w_start_val = window_obs[0]
            w_end_date, w_end_val = window_obs[-1]
            change_abs = round(w_end_val - w_start_val, 6)
            change_pct = (
                round(((w_end_val - w_start_val) / abs(w_start_val)) * 100.0, 4)
                if w_start_val != 0
                else None
            )
            min_date, min_val = min(window_obs, key=lambda item: (item[1], item[0]))
            max_date, max_val = max(window_obs, key=lambda item: (item[1], item[0]))
            mean_val = round(sum(val for _, val in window_obs) / len(window_obs), 6)
            window_stats: dict[str, Any] = {
                "start_date": w_start_date,
                "start_value": w_start_val,
                "end_date": w_end_date,
                "end_value": w_end_val,
                "change_abs": change_abs,
                "change_pct": change_pct,
                "min_date": min_date,
                "min_value": min_val,
                "max_date": max_date,
                "max_value": max_val,
                "mean_value": mean_val,
                "observation_count": len(window_obs),
            }
        else:
            window_stats = {
                "start_date": start_date,
                "start_value": None,
                "end_date": end_date,
                "end_value": None,
                "change_abs": None,
                "change_pct": None,
                "min_date": None,
                "min_value": None,
                "max_date": None,
                "max_value": None,
                "mean_value": None,
                "observation_count": 0,
            }
        result["window_stats"] = window_stats

    return result


class FredTool(BaseTool):
    """Retrieve Federal Reserve Economic Data (FRED) macro and banking time series."""

    name = "fred"
    description = (
        "Retrieve US macroeconomic and banking time-series data from FRED "
        "(e.g. UNRATE, FEDFUNDS, T10Y2Y, CPIAUCSL, GDPC1, WALCL, USREC) "
        "with exact latest value and 1-year change statistics."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "series_id": {
                "type": ["string", "null"],
                "description": "Official FRED series ID (e.g. 'UNRATE', 'FEDFUNDS', 'T10Y2Y')",
            },
            "query": {
                "type": ["string", "null"],
                "description": "Natural-language indicator description when series_id is unknown",
            },
            "lookback_months": {
                "type": "integer",
                "default": 24,
                "minimum": 1,
                "maximum": 300,
                "description": "Lookback window in months for recent_observations (1-300, default 24)",
            },
            "start_date": {
                "type": ["string", "null"],
                "description": "Optional inclusive window start date (YYYY-MM-DD) for historical comparisons",
            },
            "end_date": {
                "type": ["string", "null"],
                "description": "Optional inclusive window end date (YYYY-MM-DD) for historical comparisons",
            },
        },
    }

    def __init__(
        self,
        fred_api_key: str | None = None,
        fault_injector: FaultInjector | None = None,
        client: httpx.Client | None = None,
        timeout_s: float = 20.0,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.fred_api_key = fred_api_key.strip() if fred_api_key and fred_api_key.strip() else None
        self.fault_injector = fault_injector
        self.client = client
        self.timeout_s = timeout_s
        self.user_agent = user_agent

    def _safe_lookback(self, raw_val: Any) -> int:
        try:
            val = int(raw_val)
        except (TypeError, ValueError):
            val = 24
        return max(1, min(300, val))

    def _resolve_series_id(self, safe_args: dict[str, Any]) -> tuple[str | None, str]:
        raw_sid = str(safe_args.get("series_id") or "").strip().upper()
        raw_query = " ".join(str(safe_args.get("query") or "").strip().split())
        if raw_sid:
            return raw_sid, raw_query
        if raw_query:
            matched = _match_catalog_series(raw_query)
            return matched, raw_query
        return None, ""

    def canonical_key(self, args: dict[str, Any]) -> str:
        safe_args = args if isinstance(args, dict) else {}
        lookback = self._safe_lookback(safe_args.get("lookback_months", 24))
        resolved_sid, raw_query = self._resolve_series_id(safe_args)
        start_str = _clean_date_str(safe_args.get("start_date"))
        end_str = _clean_date_str(safe_args.get("end_date"))
        base = (
            f"series={resolved_sid}|lookback={lookback}"
            if resolved_sid
            else f"query={raw_query.lower()}|lookback={lookback}"
        )
        if start_str is not None or end_str is not None:
            return f"{base}|start={start_str or ''}|end={end_str or ''}"
        return base

    def _sanitize(self, text: str) -> str:
        return sanitize_secrets(text, [self.fred_api_key])

    def _sanitize_obj(self, obj: Any) -> Any:
        return sanitize_data(obj, [self.fred_api_key])

    def _search_series_api(
        self,
        client: httpx.Client,
        query: str,
    ) -> tuple[str | None, dict[str, Any] | None, str | None, str | None]:
        if not self.fred_api_key:
            return None, None, "not_found", "No FRED_API_KEY configured"

        if self.fault_injector is not None:
            fault = self.fault_injector.consume_fault("fred_api")
            if fault is not None:
                return None, None, "network_error", f"Injected fred_api fault during search: {fault}"

        try:
            resp = client.get(
                FRED_API_SEARCH_URL,
                params={
                    "search_text": query,
                    "api_key": self.fred_api_key,
                    "file_type": "json",
                    "limit": 5,
                },
                headers={"User-Agent": self.user_agent},
                timeout=self.timeout_s,
            )
        except httpx.TimeoutException as exc:
            return None, None, "timeout", self._sanitize(f"FRED API search timed out: {exc}")
        except httpx.HTTPError as exc:
            return None, None, "network_error", self._sanitize(f"FRED API search network error: {exc}")

        if resp.status_code != 200:
            err_type, _ = _http_status_error(resp.status_code, resp.headers)
            return None, None, err_type, self._sanitize(f"FRED API search HTTP {resp.status_code}")

        try:
            data = resp.json()
        except (json.JSONDecodeError, ValueError) as exc:
            return None, None, "parse_error", self._sanitize(f"FRED API search JSON parse error: {exc}")

        seriess = data.get("seriess", []) if isinstance(data, dict) else []
        if not isinstance(seriess, list) or not seriess:
            return None, None, "not_found", f"No FRED series matched search '{query}'"

        top = seriess[0]
        sid = str(top.get("id") or "").strip().upper()
        if not sid:
            return None, None, "not_found", f"No valid FRED series ID in search '{query}'"
        return sid, top, None, None

    def _fetch_api_observations(
        self,
        client: httpx.Client,
        series_id: str,
        lookback_months: int,
        start_date: str | None = None,
    ) -> tuple[list[tuple[str, float]] | None, dict[str, Any], str | None, str | None, dict[str, Any] | None]:
        if self.fault_injector is not None:
            fault = self.fault_injector.consume_fault("fred_api")
            if fault is not None:
                return (
                    None,
                    {},
                    "http_5xx" if fault == "http_503" else fault,
                    f"Injected fred_api fault: {fault}",
                    {"injected_fault": fault},
                )

        # Fetch at least max(lookback_months + 15, 36) months and cover optional start_date
        fetch_months = max(lookback_months + 15, 36)
        obs_start = _subtract_months(date.today(), fetch_months).isoformat()
        if start_date is not None and start_date < obs_start:
            obs_start = start_date

        try:
            resp = client.get(
                FRED_API_OBSERVATIONS_URL,
                params={
                    "series_id": series_id,
                    "api_key": self.fred_api_key,
                    "file_type": "json",
                    "observation_start": obs_start,
                    "sort_order": "asc",
                },
                headers={"User-Agent": self.user_agent},
                timeout=self.timeout_s,
            )
        except httpx.TimeoutException as exc:
            return None, {}, "timeout", self._sanitize(f"FRED API timed out: {exc}"), None
        except httpx.HTTPError as exc:
            return None, {}, "network_error", self._sanitize(f"FRED API network error: {exc}"), None

        if resp.status_code != 200:
            err_type, err_payload = _http_status_error(resp.status_code, resp.headers)
            return None, {}, err_type, self._sanitize(f"FRED API HTTP {resp.status_code}"), err_payload

        try:
            data = resp.json()
        except (json.JSONDecodeError, ValueError) as exc:
            return None, {}, "parse_error", self._sanitize(f"FRED API JSON parse error: {exc}"), None

        raw_obs = data.get("observations", []) if isinstance(data, dict) else []
        parsed: list[tuple[str, float]] = []
        if isinstance(raw_obs, list):
            for entry in raw_obs:
                if not isinstance(entry, dict):
                    continue
                d_str = str(entry.get("date") or "").strip()
                v_str = str(entry.get("value") or "").strip()
                if not d_str or not v_str or v_str == ".":
                    continue
                try:
                    date.fromisoformat(d_str)
                    parsed.append((d_str, float(v_str)))
                except ValueError:
                    continue

        if not parsed:
            return None, {}, "not_found", f"FRED API returned 0 valid observations for {series_id}", None

        series_meta: dict[str, Any] = {}
        try:
            meta_resp = client.get(
                FRED_API_SERIES_URL,
                params={
                    "series_id": series_id,
                    "api_key": self.fred_api_key,
                    "file_type": "json",
                },
                headers={"User-Agent": self.user_agent},
                timeout=self.timeout_s,
            )
            if meta_resp.status_code == 200:
                meta_json = meta_resp.json()
                seriess = meta_json.get("seriess", []) if isinstance(meta_json, dict) else []
                if isinstance(seriess, list) and seriess and isinstance(seriess[0], dict):
                    series_meta = seriess[0]
        except (httpx.HTTPError, json.JSONDecodeError, ValueError):
            pass

        return parsed, series_meta, None, None, None

    def _fetch_csv_observations(
        self,
        client: httpx.Client,
        series_id: str,
    ) -> tuple[list[tuple[str, float]] | None, str | None, str | None, dict[str, Any] | None]:
        try:
            resp = client.get(
                FRED_CSV_URL,
                params={"id": series_id},
                headers={"User-Agent": self.user_agent},
                timeout=self.timeout_s,
            )
        except httpx.TimeoutException as exc:
            return None, "timeout", self._sanitize(f"FRED CSV request timed out: {exc}"), None
        except httpx.HTTPError as exc:
            return None, "network_error", self._sanitize(f"FRED CSV network error: {exc}"), None

        if resp.status_code != 200:
            err_type, err_payload = _http_status_error(resp.status_code, resp.headers)
            return None, err_type, self._sanitize(f"FRED CSV HTTP {resp.status_code}"), err_payload

        text = resp.text or ""
        if "<html" in text[:300].lower() or "<!doctype html" in text[:300].lower():
            return None, "not_found", f"FRED series '{series_id}' not found (HTML response)", None

        parsed: list[tuple[str, float]] = []
        reader = csv.reader(io.StringIO(text))
        rows = list(reader)
        if not rows:
            return None, "parse_error", f"Empty FRED CSV response for '{series_id}'", None

        for idx, row in enumerate(rows):
            if len(row) < 2:
                continue
            d_str = row[0].strip()
            v_str = row[1].strip()
            if idx == 0 and d_str.lower() in {"date", "observation_date"}:
                continue
            if not d_str or not v_str or v_str == ".":
                continue
            try:
                date.fromisoformat(d_str)
                parsed.append((d_str, float(v_str)))
            except ValueError:
                if idx == 0:
                    continue
                return None, "parse_error", f"Malformed FRED CSV row for '{series_id}': {row!r}", None

        if not parsed:
            return None, "not_found", f"No numeric observations in FRED CSV for '{series_id}'", None

        return parsed, None, None, None

    def execute(self, args: dict[str, Any]) -> ToolResult:
        start = time.perf_counter()
        safe_args = args if isinstance(args, dict) else {}
        lookback_months = self._safe_lookback(safe_args.get("lookback_months", 24))
        series_id, raw_query = self._resolve_series_id(safe_args)
        start_date = _clean_date_str(safe_args.get("start_date"))
        end_date = _clean_date_str(safe_args.get("end_date"))
        canonical = self.canonical_key(safe_args)

        start_dt: date | None = None
        end_dt: date | None = None
        if start_date is not None:
            start_dt = _validate_iso_date(start_date)
            if start_dt is None:
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=False,
                    summary=f"FRED lookup failed: invalid start_date '{start_date}'.",
                    error=f"start_date must be YYYY-MM-DD, got {start_date!r}",
                    error_type="validation_error",
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )
        if end_date is not None:
            end_dt = _validate_iso_date(end_date)
            if end_dt is None:
                return ToolResult(
                    tool_name=self.name,
                    canonical_key=canonical,
                    success=False,
                    summary=f"FRED lookup failed: invalid end_date '{end_date}'.",
                    error=f"end_date must be YYYY-MM-DD, got {end_date!r}",
                    error_type="validation_error",
                    latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                )
        if start_dt is not None and end_dt is not None and start_dt > end_dt:
            return ToolResult(
                tool_name=self.name,
                canonical_key=canonical,
                success=False,
                summary=f"FRED lookup failed: start_date ({start_date}) is after end_date ({end_date}).",
                error=f"start_date ({start_date}) must be <= end_date ({end_date})",
                error_type="validation_error",
                latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
            )

        if not series_id and not raw_query:
            return ToolResult(
                tool_name=self.name,
                canonical_key=canonical,
                success=False,
                summary="FRED lookup failed: provide 'series_id' or 'query'.",
                error="Either series_id or query must be provided",
                error_type="validation_error",
                latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
            )

        owns_client = self.client is None
        client = self.client or httpx.Client(
            timeout=self.timeout_s,
            headers={"User-Agent": self.user_agent},
            follow_redirects=True,
        )

        try:
            search_meta: dict[str, Any] = {}
            if not series_id and raw_query:
                if self.fred_api_key:
                    resolved_sid, s_meta, s_err_type, s_err_msg = self._search_series_api(client, raw_query)
                    if resolved_sid:
                        series_id = resolved_sid
                        search_meta = s_meta or {}
                    else:
                        return ToolResult(
                            tool_name=self.name,
                            canonical_key=canonical,
                            success=False,
                            summary=f"FRED could not resolve series for '{raw_query}': {s_err_msg}",
                            error=self._sanitize(s_err_msg or f"Unresolved FRED query '{raw_query}'"),
                            error_type=s_err_type or "not_found",
                            latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                        )
                else:
                    return ToolResult(
                        tool_name=self.name,
                        canonical_key=canonical,
                        success=False,
                        summary=f"FRED could not resolve series_id for '{raw_query}' in keyless mode.",
                        error=f"Could not resolve FRED series_id for query '{raw_query}' without FRED_API_KEY",
                        error_type="not_found",
                        latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                    )

            assert series_id is not None
            canonical = f"series={series_id}|lookback={lookback_months}"
            if start_date is not None or end_date is not None:
                canonical = f"{canonical}|start={start_date or ''}|end={end_date or ''}"

            fallback_chain: list[str] = []
            fred_api_error: str | None = None
            observations: list[tuple[str, float]] | None = None
            api_series_meta: dict[str, Any] = {}

            if self.fred_api_key:
                obs_api, meta_api, api_err_type, api_err_msg, _ = self._fetch_api_observations(
                    client, series_id, lookback_months, start_date=start_date
                )
                if obs_api is not None:
                    observations = obs_api
                    api_series_meta = meta_api
                    fallback_chain = ["fred_api"]
                else:
                    fred_api_error = self._sanitize(api_err_msg or f"FRED API error ({api_err_type})")
                    fallback_chain = ["fred_api", "fred_csv"]

            if observations is None:
                if not fallback_chain:
                    fallback_chain = ["fred_csv"]
                obs_csv, csv_err_type, csv_err_msg, csv_err_payload = self._fetch_csv_observations(
                    client, series_id
                )
                if obs_csv is None:
                    raw_err_payload = self._sanitize_obj(
                        {
                            **(csv_err_payload or {}),
                            "series_id": series_id,
                            "fallback_chain": fallback_chain,
                            **({"fred_api_error": fred_api_error} if fred_api_error else {}),
                        }
                    )
                    return ToolResult(
                        tool_name=self.name,
                        canonical_key=canonical,
                        success=False,
                        summary=f"FRED fetch failed for {series_id}: {self._sanitize(csv_err_msg or '')}",
                        error=self._sanitize(csv_err_msg or f"FRED CSV error for {series_id}"),
                        error_type=csv_err_type or "network_error",
                        raw_payload=raw_err_payload,
                        latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
                    )
                observations = obs_csv

            stats = compute_fred_statistics(
                observations,
                lookback_months=lookback_months,
                start_date=start_date,
                end_date=end_date,
            )
            catalog_entry = FRED_SERIES_CATALOG.get(series_id, {})
            title = str(
                api_series_meta.get("title")
                or search_meta.get("title")
                or catalog_entry.get("title")
                or f"FRED Series {series_id}"
            )
            units = str(
                api_series_meta.get("units")
                or search_meta.get("units")
                or catalog_entry.get("units")
                or "Units"
            )
            frequency = str(
                api_series_meta.get("frequency")
                or search_meta.get("frequency")
                or catalog_entry.get("frequency")
                or "Unknown"
            )

            latest_val = stats["latest_value"]
            latest_date = stats["latest_date"]
            prior_val = stats["prior_1y_value"]
            prior_date = stats["prior_1y_date"]
            yoy_abs = stats["yoy_abs_change"]
            yoy_pct = stats["yoy_pct_change"]
            min_12m = stats["min_12m"]
            max_12m = stats["max_12m"]
            recent_obs = stats["recent_observations"]

            change_str = (
                f"1Y prior ({prior_date}): {prior_val} | 1Y change: {yoy_abs:+.4g}"
                + (f" ({yoy_pct:+.2f}%)" if yoy_pct is not None else "")
                if prior_val is not None and yoy_abs is not None
                else "1Y prior: unavailable"
            )
            range_str = (
                f"12M range: [{min_12m}, {max_12m}]"
                if min_12m is not None and max_12m is not None
                else "12M range: unavailable"
            )
            tail_preview = ", ".join(f"{pt['date']}={pt['value']}" for pt in recent_obs[-8:])
            snippet = (
                f"{title} ({series_id}, {units}, {frequency}). "
                f"Latest ({latest_date}): {latest_val}. "
                f"{change_str}. {range_str}. "
                f"Recent observations: {tail_preview}."
            )

            window_stats = stats.get("window_stats")
            if isinstance(window_stats, dict):
                if window_stats.get("observation_count", 0) > 0:
                    w_chg_abs = window_stats["change_abs"]
                    w_chg_pct = window_stats["change_pct"]
                    w_chg_str = f"{w_chg_abs:+.4g}" + (
                        f" ({w_chg_pct:+.2f}%)" if w_chg_pct is not None else ""
                    )
                    window_summary = (
                        f"Window ({window_stats['start_date']} to {window_stats['end_date']}, "
                        f"n={window_stats['observation_count']}): "
                        f"start={window_stats['start_value']}, end={window_stats['end_value']}, "
                        f"change={w_chg_str}, min={window_stats['min_value']} ({window_stats['min_date']}), "
                        f"max={window_stats['max_value']} ({window_stats['max_date']}), "
                        f"mean={window_stats['mean_value']}."
                    )
                    ordered_obs = sorted(observations, key=lambda item: item[0])
                    if start_date is not None or end_date is not None:
                        w_obs = [
                            (d_str, val)
                            for d_str, val in ordered_obs
                            if (start_date is None or d_str >= start_date)
                            and (end_date is None or d_str <= end_date)
                        ]
                    else:
                        cutoff_lb = _subtract_months(date.fromisoformat(latest_date), max(1, lookback_months))
                        w_obs = [
                            (d_str, val)
                            for d_str, val in ordered_obs
                            if date.fromisoformat(d_str) >= cutoff_lb
                        ]
                    if len(w_obs) <= 6:
                        milestones = w_obs
                    else:
                        idxs = sorted({round(i * (len(w_obs) - 1) / 5) for i in range(6)})
                        milestones = [w_obs[i] for i in idxs]
                    milestone_str = ", ".join(f"{d_str}={val}" for d_str, val in milestones)
                    snippet = f"{snippet} {window_summary} Window milestones: {milestone_str}."
                else:
                    snippet = (
                        f"{snippet} Window ({start_date or '...'} to {end_date or '...'}): "
                        "0 observations found in requested window."
                    )

            canonical_url = f"{FRED_SERIES_PAGE_BASE}/{series_id}"
            metadata = self._sanitize_obj(
                {
                    "series_id": series_id,
                    "units": units,
                    "frequency": frequency,
                    "latest_date": latest_date,
                    "latest_value": latest_val,
                    "prior_1y_date": prior_date,
                    "prior_1y_value": prior_val,
                    "yoy_abs_change": yoy_abs,
                    "yoy_pct_change": yoy_pct,
                    "min_12m": min_12m,
                    "max_12m": max_12m,
                    "fallback_chain": fallback_chain,
                    **({"window_stats": window_stats} if window_stats is not None else {}),
                    **({"fred_api_error": fred_api_error} if fred_api_error else {}),
                }
            )
            raw_payload = self._sanitize_obj(
                {
                    "series_id": series_id,
                    "title": title,
                    "units": units,
                    "frequency": frequency,
                    "lookback_months": lookback_months,
                    "fallback_chain": fallback_chain,
                    **({"fred_api_error": fred_api_error} if fred_api_error else {}),
                    **stats,
                }
            )

            evidence_item = EvidenceItem(
                id="",
                source_type="fred",
                title=f"{title} ({series_id})",
                url=canonical_url,
                snippet=snippet,
                identifier=series_id,
                published_date=latest_date,
                metadata=metadata,
            )

            return ToolResult(
                tool_name=self.name,
                canonical_key=canonical,
                success=True,
                summary=f"Retrieved FRED {series_id}: latest {latest_val} ({latest_date}); {change_str}.",
                evidence=[evidence_item],
                raw_payload=raw_payload,
                latency_ms=round((time.perf_counter() - start) * 1000.0, 2),
            )
        finally:
            if owns_client:
                client.close()
