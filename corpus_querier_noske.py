from __future__ import annotations

import os
import queue
import re
import threading
import time
import urllib.parse
from copy import copy
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk
import pandas as pd
import requests

from app_identity import APP_VERSION, PeckingBird, apply_window_icon
from concordance_sampling import (
    ACCEPTED_STATUSES,
    SamplingSettings,
    normalize_lines,
    ordered_candidates,
    surface_segment_text,
)
from input_selection import select_input_items
from run_control import (
    AUTOMATIC_PAUSE_SECONDS,
    CONSECUTIVE_FAILURE_LIMIT,
    RATE_LIMIT_PAUSE_MARGIN,
    RATE_LIMIT_WARNING_MARGIN,
    ConsecutiveFailureGuard,
    RateLimitWindow,
    RequestRateLimiter,
    RunControl,
)

APP_NAME = "Corpus Querier — NoSketch Engine"
VIEW_URL = "https://www.clarin.si/ske/bonito/run.cgi/view"
FREQS_URL = "https://www.clarin.si/ske/bonito/run.cgi/freqs"
DEFAULT_MIN_FORM_FREQUENCY = 1
DEFAULT_REQUESTS_PER_MINUTE = 100
DEFAULT_REQUESTS_PER_HOUR = 900
DEFAULT_REQUESTS_PER_DAY = 2_000
RATE_LIMIT_HISTORY_PATH = (
    Path.home() / ".corpus_querier" / "rate_limit_history.json"
)
COMMON_CORPORA = ["srwac", "hrwac22_rft1", "bswac", "slwac", "mk_wac"]
PLACEHOLDER_RE = re.compile(r"\{(?:WORD|LEMMA)\}|\b(?:WORD|LEMMA)\b")
OUTPUT_MODES = {
    "Total frequency": "total",
    "Forms only": "forms",
    "Forms with frequencies": "forms_frequencies",
    "Total + forms with frequencies": "total_forms_frequencies",
    "Concordance sample": "concordance",
}

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")


def column_letter_to_index(column: str) -> int:
    column = column.strip().upper()
    if not column or not column.isalpha():
        raise ValueError(f"Invalid Excel column: {column!r}")
    index = 0
    for character in column:
        index = index * 26 + ord(character) - ord("A") + 1
    return index - 1


def column_letters_to_indices(value: str) -> list[int]:
    columns = [item.strip() for item in value.split(",") if item.strip()]
    if not columns:
        raise ValueError("Enter at least one query column.")
    return [column_letter_to_index(item) for item in columns]


def index_to_column_letter(index: int) -> str:
    index += 1
    result = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def escape_cql_value(value: object) -> str:
    return str(value).strip().replace("\\", "\\\\").replace('"', '\\"')


def generate_cql(template: str, value: object) -> str:
    escaped = escape_cql_value(value)
    result = template.replace("{WORD}", escaped).replace("{LEMMA}", escaped)
    result = re.sub(r"\bWORD\b", lambda _: escaped, result)
    return re.sub(r"\bLEMMA\b", lambda _: escaped, result)


def format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "—"
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


@dataclass
class JobConfig:
    mode: str
    input_file: Path | None
    output_file: Path
    corpus: str
    columns: list[int]
    start_row: int
    end_row: int | None
    words_text: str
    word_source: str
    word_column: int
    templates: list[str]
    delay: float
    timeout: float
    attempts: int
    save_every: int
    min_form_frequency: int
    case_sensitive: bool
    output_mode: str
    provider_name: str = "NoSketch Engine"
    api_key: str = ""
    view_url: str = VIEW_URL
    freqs_url: str = FREQS_URL
    synchronous: bool = False
    requests_per_minute: int = DEFAULT_REQUESTS_PER_MINUTE
    requests_per_hour: int = DEFAULT_REQUESTS_PER_HOUR
    requests_per_day: int = DEFAULT_REQUESTS_PER_DAY
    rate_limit_history_path: Path | None = None
    rate_limit_key: str = ""
    allow_rate_limit_override: bool = False
    input_selection: str = "all"
    target_items: int | None = None
    random_seed: int = 1
    lines_per_item: int = 1
    minimum_hits: int = 1
    sparse_policy: str = "keep"
    context_size: int = 40


@dataclass
class QueryResult:
    total_hits: int | None
    forms: list[tuple[str, int]]
    successful_attempts: int
    duration: float


@dataclass
class QueryTask:
    row: int
    column: int
    cql: str
    input_value: str = ""
    template: str = ""
    source_values: list[object] | None = None


@dataclass
class ConcordanceResult:
    lines: list[dict]
    duration: float


class QueryError(RuntimeError):
    pass


class QueryWorker(threading.Thread):
    def __init__(
        self,
        config: JobConfig,
        events: queue.Queue,
        stop_event: threading.Event,
        run_event: threading.Event | None = None,
    ):
        super().__init__(daemon=True)
        self.config = config
        self.events = events
        self.stop_event = stop_event
        self.run_event = run_event or threading.Event()
        self.run_event.set()
        self.control = RunControl(
            self.stop_event,
            self.run_event,
            on_paused=lambda: self.emit("paused"),
        )
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": (
                f"Corpus-Querier/{APP_VERSION} "
                f"({config.provider_name} research client)"
            ),
        })
        if config.api_key:
            self.session.headers["Authorization"] = f"Bearer {config.api_key}"
        self.query_records: list[dict] = []
        self.form_records: list[dict] = []
        self.concordance_records: list[dict] = []
        self.concordance_technical_records: list[dict] = []
        self.run_started_at = datetime.now().astimezone()
        history_key = config.rate_limit_key or (
            f"{config.provider_name}:"
            f"{urllib.parse.urlparse(config.view_url).netloc}"
        )
        self.rate_limiter = RequestRateLimiter(
            (
                RateLimitWindow(
                    "minute", 60, config.requests_per_minute
                ),
                RateLimitWindow(
                    "hour", 60 * 60, config.requests_per_hour
                ),
                RateLimitWindow(
                    "day", 24 * 60 * 60, config.requests_per_day
                ),
            ),
            history_path=config.rate_limit_history_path,
            history_key=history_key,
        )

    def _require_running(self) -> None:
        if not self.control.wait_until_running():
            raise InterruptedError

    def _wait(self, seconds: float) -> None:
        if not self.control.wait(seconds):
            raise InterruptedError

    def _automatic_pause(self) -> bool:
        self.log(
            f"{CONSECUTIVE_FAILURE_LIMIT} consecutive queries failed. "
            "Starting a 24-hour safety pause. Use Resume to continue sooner, "
            "or Stop & save to end the run."
        )
        self.emit(
            "auto_paused",
            seconds=AUTOMATIC_PAUSE_SECONDS,
            resume_at=time.time() + AUTOMATIC_PAUSE_SECONDS,
        )
        reason = self.control.automatic_pause(AUTOMATIC_PAUSE_SECONDS)
        if reason == "stopped":
            return False
        self.emit("auto_resumed", reason=reason)
        if reason == "elapsed":
            self.log("The 24-hour safety pause ended automatically. Resuming queries.")
        else:
            self.log("The automatic safety pause was interrupted. Resuming queries.")
        return True

    def _wait_for_rate_capacity(self) -> None:
        """Pause before a request when any rolling quota reaches its reserve."""

        while True:
            self._require_running()
            snapshot = self.rate_limiter.inspect()

            for window_name in snapshot.warnings:
                remaining = snapshot.remaining[window_name]
                count = snapshot.counts[window_name]
                limit = next(
                    window.limit
                    for window in self.rate_limiter.windows
                    if window.name == window_name
                )
                self.log(
                    "Rate-limit warning: "
                    f"{count:,}/{limit:,} requests used in the rolling "
                    f"{window_name} window; {remaining:,} remain."
                )
                self.emit(
                    "rate_warning",
                    window=window_name,
                    count=count,
                    limit=limit,
                    remaining=remaining,
                )

            if snapshot.pause_until is None:
                return

            now = self.rate_limiter.clock()
            seconds = max(0.05, snapshot.pause_until - now)
            windows = ", ".join(snapshot.pause_windows)
            resume_text = datetime.fromtimestamp(
                snapshot.pause_until
            ).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
            details = "; ".join(
                f"{name}: {snapshot.remaining[name]} remaining"
                for name in snapshot.pause_windows
            )
            self.log(
                "Automatic rate-limit pause: the configured reserve of "
                f"{RATE_LIMIT_PAUSE_MARGIN} requests has been reached "
                f"({details}). The next safe check is at {resume_text}. "
                "Stop & save remains available."
            )
            self.emit(
                "rate_paused",
                seconds=seconds,
                resume_at=snapshot.pause_until,
                windows=windows,
                details=details,
            )
            reason = self.control.automatic_pause(seconds)
            if reason == "stopped":
                raise InterruptedError
            if reason == "resumed":
                if self.config.allow_rate_limit_override:
                    self.rate_limiter.clear_history()
                    self.emit("rate_resumed", overridden=True)
                    self.log(
                        "NoSketch rate-limit pause manually overridden. "
                        "Resuming immediately with a fresh local request count."
                    )
                    return
                self.log(
                    "Resume was requested before the quota window cleared; "
                    "checking the rate-limit reserve again."
                )

            # Recalculate all rolling windows. A manual early resume cannot
            # bypass the three-request safety reserve.
            refreshed = self.rate_limiter.inspect()
            if refreshed.pause_until is None:
                self.emit("rate_resumed")
                self.log("Rate-limit reserve restored. Resuming queries.")
                return

    def emit(self, kind: str, **payload) -> None:
        self.events.put((kind, payload))

    def log(self, text: str) -> None:
        self.emit("log", text=text)

    @staticmethod
    def parse_forms_response(data: dict) -> dict[str, int]:
        """Return {word form: frequency} from a Sketch Engine freqs response."""

        if "Blocks" not in data:
            raise QueryError("Response does not contain 'Blocks'.")

        forms: dict[str, int] = {}

        for block in data.get("Blocks", []):
            for item in block.get("Items", []):
                word_values = item.get("Word", [])

                if not word_values:
                    continue

                form = str(word_values[0].get("n", "")).strip()

                if not form:
                    continue

                # This NoSketch Engine Bonito service uses "frq"; newer Sketch Engine
                # documentation uses "freq". Support both variants.
                frequency = int(item.get("frq", item.get("freq", 0)))
                forms[form] = max(forms.get(form, 0), frequency)

        return forms

    def _prepare_forms(self, forms: dict[str, int]) -> list[tuple[str, int]]:
        """Apply capitalization grouping and the user's frequency threshold."""

        if self.config.case_sensitive:
            filtered = {
                form: frequency
                for form, frequency in forms.items()
                if frequency >= self.config.min_form_frequency
            }
        else:
            grouped: dict[str, tuple[str, int, int]] = {}
            for form, frequency in forms.items():
                key = form.casefold()
                if key not in grouped:
                    grouped[key] = (form, frequency, frequency)
                    continue
                representative, representative_frequency, total = grouped[key]
                if frequency > representative_frequency:
                    representative = form
                    representative_frequency = frequency
                grouped[key] = (
                    representative,
                    representative_frequency,
                    total + frequency,
                )
            filtered = {
                representative: total
                for representative, _, total in grouped.values()
                if total >= self.config.min_form_frequency
            }

        return sorted(
            filtered.items(),
            key=lambda pair: (-pair[1], pair[0].casefold(), pair[0]),
        )

    def fetch_result(self, cql: str) -> QueryResult:
        """Run all attempts and return the requested total and/or word forms."""

        needs_forms = self.config.output_mode in {
            "forms", "forms_frequencies", "total_forms_frequencies"
        }
        params = {
            "corpname": self.config.corpus,
            "q": f"q{cql}",
            "format": "json",
        }
        endpoint = self.config.view_url
        if needs_forms:
            endpoint = self.config.freqs_url
            params.update(
                {
                    # The first token matched by the CQL expression.
                    "fcrit": "word/ 0",
                    # Always retrieve all forms. Filtering happens locally so
                    # case variants can be combined before applying a threshold.
                    "flimit": 1,
                    "ml": 1,
                }
            )
        else:
            params.update({"pagesize": 1, "ctxattrs": "word,tag"})

        if self.config.synchronous or self.config.output_mode == "concordance":
            # Current Sketch Engine uses ``asyn``. Keeping this provider-specific
            # avoids changing the established NoSketch Engine behaviour.
            params["asyn"] = 0

        full_url = f"{endpoint}?{urllib.parse.urlencode(params)}"
        last_error: Exception | None = None
        totals: list[int] = []
        combined_forms: dict[str, int] = {}
        successful_attempts = 0
        started = time.monotonic()

        for attempt in range(1, self.config.attempts + 1):
            self._require_running()
            self.log(f"Attempt {attempt}/{self.config.attempts}")
            self.log(f"Querying: {full_url}")
            try:
                self._wait_for_rate_capacity()
                self.rate_limiter.record_request()
                response = self.session.get(
                    endpoint,
                    params=params,
                    timeout=self.config.timeout,
                )
                if response.status_code in {401, 403}:
                    raise QueryError(
                        "Authentication failed or this account cannot access "
                        f"corpus '{self.config.corpus}'."
                    )
                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    message = "Sketch Engine rate limit reached (HTTP 429)."
                    if retry_after:
                        message += f" Retry after {retry_after} seconds."
                    raise QueryError(message)
                response.raise_for_status()
                data = response.json()
                if data.get("error"):
                    raise QueryError(str(data["error"]))

                size_field = next(
                    (name for name in ("fullsize", "concsize") if name in data),
                    None,
                )
                if size_field is None:
                    raise QueryError(
                        "Response does not contain 'fullsize' or 'concsize'."
                    )

                total = int(data[size_field])
                totals.append(total)
                successful_attempts += 1

                if needs_forms:
                    attempt_forms = self.parse_forms_response(data)
                    for form, frequency in attempt_forms.items():
                        combined_forms[form] = max(
                            combined_forms.get(form, 0), frequency
                        )
                    preview = "; ".join(
                        form
                        for form, _ in sorted(
                            attempt_forms.items(),
                            key=lambda pair: (-pair[1], pair[0].casefold()),
                        )[:10]
                    )
                    self.log(
                        f"Attempt {attempt}: {total:,} total hits; "
                        f"{len(attempt_forms):,} distinct forms"
                        + (f" — {preview}" if preview else "")
                    )
                else:
                    self.log(f"Hits on attempt {attempt}: {total:,}")
            except InterruptedError:
                raise
            except Exception as error:
                last_error = error
                self.log(f"Error: {error}")

            if attempt < self.config.attempts:
                self._wait(1)

        if not successful_attempts:
            raise QueryError(str(last_error or "All query attempts failed."))

        duration = time.monotonic() - started
        total_hits = max(totals)
        forms = self._prepare_forms(combined_forms) if needs_forms else []
        self.log(
            f"Combined result: {total_hits:,} total hits; "
            f"{len(forms):,} forms above threshold "
            f"({successful_attempts}/{self.config.attempts} successful attempts; "
            f"{duration:.1f} s)"
        )
        return QueryResult(total_hits, forms, successful_attempts, duration)

    def fetch_concordance(self, cql: str, requested: int) -> ConcordanceResult:
        """Return one successful server-side random sample; retry failures only."""
        params: list[tuple[str, object]] = [
            ("corpname", self.config.corpus), ("q", f"q{cql}"),
            ("q", f"r{requested}"), ("pagesize", requested),
            ("fromp", 1), ("format", "json"),
            ("ctxattrs", "word,lemma,tag"),
            ("ctxsize", self.config.context_size),
        ]
        if self.config.synchronous or self.config.output_mode == "concordance":
            params.append(("asyn", 0))
        last_error: Exception | None = None
        started = time.monotonic()
        for attempt in range(1, self.config.attempts + 1):
            self._require_running()
            self.log(f"Sample attempt {attempt}/{self.config.attempts}")
            try:
                self._wait_for_rate_capacity()
                self.rate_limiter.record_request()
                response = self.session.get(
                    self.config.view_url, params=params,
                    timeout=self.config.timeout,
                )
                if response.status_code in {401, 403}:
                    raise QueryError("Authentication failed or corpus access was denied.")
                if response.status_code == 429:
                    raise QueryError("Rate limit reached (HTTP 429).")
                response.raise_for_status()
                data = response.json()
                if data.get("error"):
                    raise QueryError(str(data["error"]))
                try:
                    lines = normalize_lines(data, requested)
                except ValueError as error:
                    raise QueryError(str(error)) from error
                return ConcordanceResult(lines, time.monotonic() - started)
            except InterruptedError:
                raise
            except Exception as error:
                last_error = error
                self.log(f"Sample error: {error}")
                if attempt < self.config.attempts:
                    self._wait(1)
        raise QueryError(str(last_error or "Concordance sampling failed."))

    def load_job(self) -> tuple[pd.DataFrame, list[QueryTask]]:
        cfg = self.config
        if cfg.mode == "existing":
            # Query columns begin as text but later receive integer counts and
            # error markers. Explicit object dtype keeps this valid on pandas 3.
            dataframe = pd.read_excel(cfg.input_file, header=None).astype(object)
            end_row = min(cfg.end_row or len(dataframe), len(dataframe))
            if cfg.start_row > len(dataframe):
                raise ValueError("The starting row is outside the spreadsheet.")
            tasks = []
            for row in range(cfg.start_row - 1, end_row):
                for column in cfg.columns:
                    if column >= len(dataframe.columns):
                        raise ValueError(f"Column {index_to_column_letter(column)} is outside the spreadsheet.")
                    value = dataframe.iat[row, column]
                    if pd.isna(value) or not str(value).strip():
                        continue
                    cql = str(value).strip()
                    if not cql.startswith("["):
                        self.log(f"Skipped invalid CQL at {index_to_column_letter(column)}{row + 1}: {cql}")
                        continue
                    tasks.append(QueryTask(
                        row, column, cql, input_value=cql,
                        source_values=dataframe.iloc[row].tolist(),
                    ))
            if cfg.output_mode != "concordance" and cfg.input_selection == "random":
                candidate_rows = sorted({task.row for task in tasks})
                selected_rows = set(select_input_items(
                    candidate_rows,
                    selection=cfg.input_selection,
                    sample_size=cfg.target_items,
                    random_seed=cfg.random_seed,
                ))
                tasks = [task for task in tasks if task.row in selected_rows]
                self.log(
                    f"Randomly selected {len(selected_rows):,} of "
                    f"{len(candidate_rows):,} eligible spreadsheet rows "
                    f"(seed {cfg.random_seed}). All selected query columns "
                    "will be processed for each row."
                )
            return dataframe, tasks

        if cfg.word_source == "spreadsheet":
            source = pd.read_excel(cfg.input_file, header=None).astype(object)
            if cfg.word_column >= len(source.columns):
                raise ValueError("The selected word column is outside the spreadsheet.")
            end_row = min(cfg.end_row or len(source), len(source))
            selected_rows = []
            for source_row in range(cfg.start_row - 1, end_row):
                value = source.iat[source_row, cfg.word_column]
                if not pd.isna(value) and str(value).strip():
                    selected_rows.append((source_row, str(value).strip(), source.iloc[source_row].tolist()))
            words = [item[1] for item in selected_rows]
        else:
            words = [item.strip() for item in re.split(r"[,;\n]+", cfg.words_text) if item.strip()]
            selected_rows = [(index, word, [word]) for index, word in enumerate(words)]

        if not words:
            raise ValueError("No words or lemmas were supplied.")
        if not cfg.templates:
            raise ValueError("Enter at least one CQL template.")

        if cfg.output_mode != "concordance" and cfg.input_selection == "random":
            candidate_count = len(selected_rows)
            selected_rows = select_input_items(
                selected_rows,
                selection=cfg.input_selection,
                sample_size=cfg.target_items,
                random_seed=cfg.random_seed,
            )
            words = [item[1] for item in selected_rows]
            self.log(
                f"Randomly selected {len(selected_rows):,} of "
                f"{candidate_count:,} input items (seed {cfg.random_seed}). "
                "Every CQL template will be generated for each selected item."
            )

        dataframe = pd.DataFrame([["INPUT", *cfg.templates]], dtype=object)
        tasks = []
        for source_row, word, source_values in selected_rows:
            row = len(dataframe)
            queries = [generate_cql(template, word) for template in cfg.templates]
            dataframe.loc[row] = [word, *queries]
            for offset, (template, cql) in enumerate(
                zip(cfg.templates, queries), start=1
            ):
                tasks.append(
                    QueryTask(
                        source_row if cfg.output_mode == "concordance" else row,
                        offset, cql, input_value=word, template=template,
                        source_values=source_values,
                    )
                )
        return dataframe, tasks

    @staticmethod
    def _style_worksheet(worksheet, header_color: str = "2563EB") -> None:
        """Apply lightweight formatting to a structured result sheet."""

        worksheet.freeze_panes = "A2"
        worksheet.auto_filter.ref = worksheet.dimensions
        for cell in worksheet[1]:
            font = copy(cell.font)
            font.bold = True
            font.color = "FFFFFF"
            cell.font = font
            fill = copy(cell.fill)
            fill.fill_type = "solid"
            fill.fgColor.rgb = header_color
            cell.fill = fill
        for column_cells in worksheet.columns:
            values = [str(cell.value or "") for cell in column_cells]
            width = min(max((len(value) for value in values), default=8) + 2, 60)
            worksheet.column_dimensions[column_cells[0].column_letter].width = width

    def save(self, dataframe: pd.DataFrame) -> None:
        self.config.output_file.parent.mkdir(parents=True, exist_ok=True)

        if self.config.output_mode == "concordance":
            information = [
                ("Application", f"Corpus Querier — {self.config.provider_name} {APP_VERSION}"),
                ("Corpus", self.config.corpus),
                ("Retrieval type", "Concordance sample"),
                ("Input selection", self.config.input_selection),
                ("Target eligible items", self.config.target_items or "all"),
                ("Random seed", self.config.random_seed),
                ("Lines per item", self.config.lines_per_item),
                ("Minimum hits", self.config.minimum_hits),
                ("Sparse-item policy", self.config.sparse_policy),
                ("Context size", self.config.context_size),
                (
                    "Technical-data sheet",
                    "RAW Technical Data contains the original annotated "
                    "word/lemma/tag tokens",
                ),
                ("Started", self.run_started_at.isoformat(timespec="seconds")),
                ("Last saved", datetime.now().astimezone().isoformat(timespec="seconds")),
            ]
            with pd.ExcelWriter(self.config.output_file, engine="openpyxl") as writer:
                pd.DataFrame(self.concordance_records).to_excel(
                    writer, sheet_name="Concordance Lines", index=False
                )
                pd.DataFrame(self.concordance_technical_records).to_excel(
                    writer, sheet_name="RAW Technical Data", index=False
                )
                pd.DataFrame(self.query_records).to_excel(
                    writer, sheet_name="Item Summary", index=False
                )
                pd.DataFrame(information, columns=["SETTING", "VALUE"]).to_excel(
                    writer, sheet_name="Run Information", index=False
                )
                for name, sheet in writer.sheets.items():
                    self._style_worksheet(
                        sheet,
                        header_color="B45309"
                        if name == "RAW Technical Data"
                        else "2563EB",
                    )
            self.log(f"Saved concordance workbook: {self.config.output_file}")
            return

        # Total-frequency mode intentionally preserves the original workbook
        # layout and replaces each processed CQL cell with its hit count.
        if self.config.output_mode == "total":
            dataframe.to_excel(self.config.output_file, index=False, header=False)
            self.log(f"Saved: {self.config.output_file}")
            return

        query_columns = [
            "QUERY ID", "SOURCE CELL", "INPUT", "TEMPLATE", "CQL",
        ]
        if self.config.output_mode == "total_forms_frequencies":
            query_columns.append("TOTAL HITS")
        query_columns.extend(
            ["DISTINCT FORMS", "STATUS", "ATTEMPTS", "DURATION (S)", "ERROR"]
        )

        form_columns = ["QUERY ID", "INPUT", "FORM"]
        if self.config.output_mode in {
            "forms_frequencies", "total_forms_frequencies"
        }:
            form_columns.append("FREQUENCY")
        if self.config.output_mode == "total_forms_frequencies":
            form_columns.append("% OF TOTAL")
        form_columns.append("RANK")

        output_label = next(
            label for label, value in OUTPUT_MODES.items()
            if value == self.config.output_mode
        )
        run_information = [
            (
                "Application",
                f"Corpus Querier — {self.config.provider_name} {APP_VERSION}",
            ),
            ("Corpus", self.config.corpus),
            ("Output type", output_label),
            ("Input selection", self.config.input_selection),
            ("Random sample size", self.config.target_items or "all"),
            ("Random seed", self.config.random_seed),
            ("Capitalization", "Sensitive" if self.config.case_sensitive else "Ignored and combined"),
            ("Minimum attestations", self.config.min_form_frequency),
            ("Attempts per query", self.config.attempts),
            ("Delay between queries (s)", self.config.delay),
            ("Request timeout (s)", self.config.timeout),
            ("Request limit per minute", self.config.requests_per_minute),
            ("Request limit per hour", self.config.requests_per_hour),
            ("Request limit per day", self.config.requests_per_day),
            ("Rate-limit warning reserve", RATE_LIMIT_WARNING_MARGIN),
            ("Rate-limit pause reserve", RATE_LIMIT_PAUSE_MARGIN),
            ("Started", self.run_started_at.isoformat(timespec="seconds")),
            ("Last saved", datetime.now().astimezone().isoformat(timespec="seconds")),
        ]

        queries_frame = pd.DataFrame(self.query_records, columns=query_columns)
        forms_frame = pd.DataFrame(self.form_records, columns=form_columns)
        information_frame = pd.DataFrame(run_information, columns=["SETTING", "VALUE"])

        with pd.ExcelWriter(self.config.output_file, engine="openpyxl") as writer:
            queries_frame.to_excel(writer, sheet_name="Queries", index=False)
            forms_frame.to_excel(writer, sheet_name="Forms", index=False)
            information_frame.to_excel(writer, sheet_name="Run Information", index=False)
            self._style_worksheet(writer.sheets["Queries"])
            self._style_worksheet(writer.sheets["Forms"])
            self._style_worksheet(writer.sheets["Run Information"])

        self.log(f"Saved structured workbook: {self.config.output_file}")

    def _restore_concordance_checkpoint(self) -> set[str]:
        path = self.config.output_file
        if not path.exists():
            return set()
        try:
            information = pd.read_excel(path, sheet_name="Run Information")
            saved = dict(zip(information["SETTING"], information["VALUE"]))
            expected = {
                "Corpus": self.config.corpus,
                "Random seed": self.config.random_seed,
                "Lines per item": self.config.lines_per_item,
                "Minimum hits": self.config.minimum_hits,
            }
            mismatches = [
                name for name, value in expected.items()
                if str(saved.get(name)) != str(value)
            ]
            if mismatches:
                raise ValueError(
                    "Existing concordance checkpoint uses different settings: "
                    + ", ".join(mismatches)
                )
            summary = pd.read_excel(path, sheet_name="Item Summary").astype(object)
            lines = pd.read_excel(path, sheet_name="Concordance Lines").astype(object)
            self.query_records = summary.where(pd.notna(summary), None).to_dict("records")
            self.concordance_records = lines.where(pd.notna(lines), None).to_dict("records")
            try:
                technical = pd.read_excel(
                    path, sheet_name="RAW Technical Data"
                ).astype(object)
                self.concordance_technical_records = technical.where(
                    pd.notna(technical), None
                ).to_dict("records")
            except ValueError:
                # Backward compatibility for checkpoints created before the
                # readable/technical split.  Their displayed contexts contain
                # the original annotated token strings.
                self.concordance_technical_records = []
                for record in self.concordance_records:
                    technical_record = dict(record)
                    for name in ("LEFT CONTEXT", "MATCH", "RIGHT CONTEXT"):
                        raw_value = str(record.get(name) or "")
                        technical_record[
                            f"RAW {name} (word/lemma/tag)"
                        ] = raw_value
                        record[name] = surface_segment_text([{"str": raw_value}])
                    self.concordance_technical_records.append(
                        technical_record
                    )
            completed = {str(row["QUERY ID"]) for row in self.query_records}
            self.log(f"Resuming concordance run: {len(completed):,} attempted items restored.")
            return completed
        except ValueError:
            raise
        except Exception as error:
            raise ValueError(
                "The selected output file exists but is not a valid matching "
                "concordance checkpoint. Choose a new output file."
            ) from error

    def _run_concordance(self, dataframe: pd.DataFrame, tasks: list[QueryTask], started: float) -> None:
        cfg = self.config
        if cfg.mode == "generated" and len(cfg.templates) != 1:
            raise ValueError("Concordance sampling currently requires exactly one CQL template.")
        settings = SamplingSettings(
            cfg.input_selection, cfg.target_items, cfg.random_seed,
            cfg.lines_per_item, cfg.minimum_hits, cfg.sparse_policy,
            cfg.context_size,
        )
        settings.validate(len(tasks))
        candidates = ordered_candidates(tasks, settings)
        target = cfg.target_items if cfg.input_selection == "random" else len(candidates)
        restored = self._restore_concordance_checkpoint()
        accepted = sum(
            row.get("STATUS") in ACCEPTED_STATUSES
            for row in self.query_records
        )
        attempted = len(restored)
        failures = sum(row.get("STATUS") == "ERROR" for row in self.query_records)
        failure_guard = ConsecutiveFailureGuard()
        self.emit("started", total=target)
        self.log(
            f"Concordance sampling: target {target:,} item(s), "
            f"{cfg.lines_per_item:,} random line(s) per item, seed {cfg.random_seed}."
        )
        for task in candidates:
            if cfg.input_selection == "random" and accepted >= target:
                break
            query_id = f"R{task.row + 1:06d}C{task.column + 1:03d}"
            if query_id in restored:
                continue
            self._require_running()
            attempted += 1
            cell = f"{index_to_column_letter(task.column)}{task.row + 1}"
            self.emit("current", position=min(accepted + 1, target), cell=cell, cql=task.cql)
            self.log(f"\nCandidate {attempted:,}: {task.input_value}\nRunning query: {task.cql}")
            status = "ERROR"
            error = ""
            total_hits: int | None = None
            saved_lines = 0
            duration = 0.0
            try:
                count = self.fetch_result(task.cql)
                total_hits = int(count.total_hits or 0)
                duration += count.duration
                if total_hits == 0:
                    status = "ZERO HITS"
                    failure_guard.record_success()
                elif total_hits < cfg.minimum_hits and cfg.sparse_policy != "keep":
                    status = "REPLACED SPARSE" if cfg.input_selection == "random" else "EXCLUDED SPARSE"
                    failure_guard.record_success()
                else:
                    wanted = min(cfg.lines_per_item, total_hits)
                    sample = self.fetch_concordance(task.cql, wanted)
                    duration += sample.duration
                    source = {
                        f"SOURCE {index_to_column_letter(index)}": value
                        for index, value in enumerate(task.source_values or [task.input_value])
                    }
                    for rank, line in enumerate(sample.lines, start=1):
                        shared = {
                            **source, "QUERY ID": query_id,
                            "INPUT ROW": task.row + 1, "ITEM": task.input_value,
                            "CQL": task.cql, "TOTAL HITS": total_hits,
                            "SAMPLE RANK": rank,
                        }
                        raw_keys = {
                            key: value for key, value in line.items()
                            if key.startswith("RAW ")
                        }
                        clean_keys = {
                            key: value for key, value in line.items()
                            if not key.startswith("RAW ")
                        }
                        self.concordance_records.append({
                            **shared, **clean_keys,
                        })
                        self.concordance_technical_records.append({
                            **shared, **raw_keys,
                            "CORPUS REFERENCE": line["CORPUS REFERENCE"],
                            "TOKEN NUMBER": line["TOKEN NUMBER"],
                        })
                    saved_lines = len(sample.lines)
                    status = "ACCEPTED" if total_hits >= cfg.minimum_hits else "RETAINED SPARSE"
                    accepted += 1
                    failure_guard.record_success()
            except InterruptedError:
                break
            except QueryError as exception:
                error = str(exception)
                failures += 1
                pause_due = failure_guard.record_failure()
            else:
                pause_due = False
            self.query_records.append({
                "QUERY ID": query_id, "INPUT ROW": task.row + 1,
                "ITEM": task.input_value, "TEMPLATE": task.template,
                "CQL": task.cql, "TOTAL HITS": total_hits,
                "REQUESTED LINES": cfg.lines_per_item,
                "SAVED LINES": saved_lines, "STATUS": status,
                "DURATION (S)": round(duration, 3), "ERROR": error,
            })
            self.save(dataframe)
            if pause_due and not self._automatic_pause():
                break
            elapsed = time.monotonic() - started
            self.emit("progress", completed=accepted, failed=failures,
                      processed=min(accepted, target), total=target,
                      elapsed=elapsed, eta=None)
            if task is not candidates[-1]:
                self._wait(cfg.delay)
        self.save(dataframe)
        self.emit("finished", stopped=self.stop_event.is_set(), completed=accepted,
                  failed=failures, elapsed=time.monotonic() - started,
                  output=str(cfg.output_file))

    def run(self) -> None:
        started = time.monotonic()
        completed = failed = 0
        failure_guard = ConsecutiveFailureGuard()
        dataframe: pd.DataFrame | None = None
        try:
            dataframe, tasks = self.load_job()
            total = len(tasks)
            if not total:
                raise ValueError("No valid CQL queries were found.")
            if self.config.output_mode == "concordance":
                self._run_concordance(dataframe, tasks, started)
                return
            self.emit("started", total=total)
            self.log(f"Prepared {total:,} queries for corpus '{self.config.corpus}'.")
            rate_snapshot = self.rate_limiter.inspect()
            self.log(
                "Rolling request protection: "
                f"{self.config.requests_per_minute:,}/minute, "
                f"{self.config.requests_per_hour:,}/hour, "
                f"{self.config.requests_per_day:,}/day. "
                f"Warning reserve: {RATE_LIMIT_WARNING_MARGIN}; "
                f"automatic-pause reserve: {RATE_LIMIT_PAUSE_MARGIN}."
            )
            self.log(
                "Current recorded usage — "
                + ", ".join(
                    f"{name}: {rate_snapshot.counts[name]:,}"
                    for name in ("minute", "hour", "day")
                )
                + "."
            )

            for position, task in enumerate(tasks, start=1):
                if not self.control.wait_until_running():
                    break
                row, column, cql = task.row, task.column, task.cql
                cell = f"{index_to_column_letter(column)}{row + 1}"
                query_id = f"Q{position:06d}"
                self.emit("current", position=position, cell=cell, cql=cql)
                self.log(f"\n[{position:,}/{total:,}] Cell {cell}\nRunning query: {cql}")
                pause_due = False
                try:
                    result = self.fetch_result(cql)
                    if self.config.output_mode == "total":
                        dataframe.iat[row, column] = int(result.total_hits or 0)
                    else:
                        self.query_records.append(
                            {
                                "QUERY ID": query_id,
                                "SOURCE CELL": cell,
                                "INPUT": task.input_value,
                                "TEMPLATE": task.template,
                                "CQL": cql,
                                "TOTAL HITS": int(result.total_hits or 0),
                                "DISTINCT FORMS": len(result.forms),
                                "STATUS": "SUCCESS",
                                "ATTEMPTS": result.successful_attempts,
                                "DURATION (S)": round(result.duration, 3),
                                "ERROR": "",
                            }
                        )
                        for rank, (form, frequency) in enumerate(
                            result.forms, start=1
                        ):
                            percentage = (
                                frequency / result.total_hits * 100
                                if result.total_hits else 0
                            )
                            self.form_records.append(
                                {
                                    "QUERY ID": query_id,
                                    "INPUT": task.input_value,
                                    "FORM": form,
                                    "FREQUENCY": frequency,
                                    "% OF TOTAL": round(percentage, 6),
                                    "RANK": rank,
                                }
                            )
                    completed += 1
                    failure_guard.record_success()
                    self.emit(
                        "result",
                        success=True,
                        hits=result.total_hits,
                        forms=result.forms,
                        attempts=result.successful_attempts,
                        duration=result.duration,
                    )
                except InterruptedError:
                    break
                except QueryError as error:
                    if self.config.output_mode == "total":
                        dataframe.iat[row, column] = "ERROR"
                    else:
                        self.query_records.append(
                            {
                                "QUERY ID": query_id,
                                "SOURCE CELL": cell,
                                "INPUT": task.input_value,
                                "TEMPLATE": task.template,
                                "CQL": cql,
                                "TOTAL HITS": None,
                                "DISTINCT FORMS": 0,
                                "STATUS": "ERROR",
                                "ATTEMPTS": 0,
                                "DURATION (S)": None,
                                "ERROR": str(error),
                            }
                        )
                    failed += 1
                    pause_due = failure_guard.record_failure()
                    self.log(f"Query failed: {error}")
                    self.emit("result", success=False, error=str(error))

                processed = completed + failed
                elapsed = time.monotonic() - started
                eta = (elapsed / processed) * (total - processed) if processed else None
                self.emit("progress", completed=completed, failed=failed, processed=processed,
                          total=total, elapsed=elapsed, eta=eta)
                if processed % self.config.save_every == 0:
                    self.save(dataframe)
                if pause_due:
                    self.save(dataframe)
                    if not self._automatic_pause():
                        break
                if position < total:
                    try:
                        self._wait(self.config.delay)
                    except InterruptedError:
                        break

            self.save(dataframe)
            stopped = self.stop_event.is_set()
            self.emit("finished", stopped=stopped, completed=completed, failed=failed,
                      elapsed=time.monotonic() - started, output=str(self.config.output_file))
        except Exception as error:
            if dataframe is not None:
                try:
                    self.save(dataframe)
                except Exception:
                    pass
            self.emit("fatal", error=str(error))
        finally:
            self.session.close()


class CorpusQuerierNoSketchApp(ctk.CTk):
    provider_name = "NoSketch Engine"
    provider_subtitle = "NoSketch Engine corpus research"
    available_corpora = COMMON_CORPORA
    default_corpus = "srwac"
    requires_api_key = False
    api_key_environment_variable = ""
    view_url = VIEW_URL
    freqs_url = FREQS_URL
    corp_info_url = ""
    synchronous_queries = False
    allow_rate_limit_manual_override = True

    def __init__(self):
        super().__init__(className="CorpusQuerier")
        apply_window_icon(self)
        self.app_name = f"Corpus Querier — {self.provider_name}"
        self.api_key = ctk.StringVar(
            value=(
                os.environ.get(self.api_key_environment_variable, "")
                if self.api_key_environment_variable
                else ""
            )
        )
        self.title(f"{self.app_name} {APP_VERSION}")
        self.geometry("1220x820")
        self.minsize(1060, 720)
        self.events: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.run_event = threading.Event()
        self.run_event.set()
        self.auto_pause_until = 0.0
        self.auto_pause_reason = ""
        self.worker: QueryWorker | None = None
        self.total = 0
        self.output_mode = ctk.StringVar(value="Total frequency")
        self.form_option_widgets = []
        self.selection_option_widgets = []
        self.concordance_option_widgets = []

        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self._build_sidebar()
        self._build_workspace()
        self.after(100, self._poll_events)
        self.protocol("WM_DELETE_WINDOW", self._close)

    def _build_sidebar(self) -> None:
        side = ctk.CTkFrame(self, width=250, corner_radius=0, fg_color=("#E8EEF5", "#111827"))
        side.grid(row=0, column=0, sticky="nsew")
        side.grid_propagate(False)
        self.pecking_bird = PeckingBird(side)
        self.pecking_bird.pack(anchor="w", padx=20, pady=(12, 0))
        ctk.CTkLabel(side, text="CORPUS\nQUERIER", font=ctk.CTkFont(size=26, weight="bold"),
                     justify="left").pack(anchor="w", padx=28, pady=(2, 4))
        ctk.CTkLabel(side, text=f"{self.provider_subtitle} · v{APP_VERSION}", text_color=("#526070", "#94A3B8"),
                     font=ctk.CTkFont(size=13)).pack(anchor="w", padx=28, pady=(0, 30))
        self.status_pill = ctk.CTkLabel(side, text="●  READY", fg_color=("#D9F7E8", "#123D2B"),
                                        text_color=("#087443", "#6EE7B7"), corner_radius=12, height=34)
        self.status_pill.pack(fill="x", padx=24)
        ctk.CTkLabel(side, text="RUN SUMMARY", font=ctk.CTkFont(size=11, weight="bold"),
                     text_color=("#64748B", "#94A3B8")).pack(anchor="w", padx=28, pady=(32, 10))
        self.summary_labels = {}
        for key, title in [("total", "Total queries"), ("done", "Completed"), ("failed", "Failed"),
                           ("elapsed", "Elapsed"), ("eta", "Estimated left")]:
            row = ctk.CTkFrame(side, fg_color="transparent")
            row.pack(fill="x", padx=28, pady=5)
            ctk.CTkLabel(row, text=title, text_color=("#526070", "#94A3B8")).pack(side="left")
            label = ctk.CTkLabel(row, text="0" if key in {"total", "done", "failed"} else "—",
                                 font=ctk.CTkFont(weight="bold"))
            label.pack(side="right")
            self.summary_labels[key] = label
        ctk.CTkLabel(side, text="Appearance", text_color=("#526070", "#94A3B8")).pack(anchor="w", padx=28, pady=(35, 6))
        ctk.CTkOptionMenu(side, values=["Dark", "Light", "System"], command=ctk.set_appearance_mode,
                          height=34).pack(fill="x", padx=24)

    def _build_workspace(self) -> None:
        main = ctk.CTkFrame(self, fg_color="transparent")
        main.grid(row=0, column=1, sticky="nsew", padx=24, pady=22)
        main.grid_columnconfigure(0, weight=1)
        monitor_row = 3 if self.requires_api_key else 2
        main.grid_rowconfigure(monitor_row, weight=1)

        header = ctk.CTkFrame(main, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 14))
        ctk.CTkLabel(header, text="Configure query run", font=ctk.CTkFont(size=25, weight="bold")).pack(side="left")
        self.stop_button = ctk.CTkButton(header, text="Stop & save", fg_color="#B91C1C", hover_color="#991B1B",
                                         state="disabled", command=self._stop)
        self.stop_button.pack(side="right", padx=(10, 0))
        self.pause_button = ctk.CTkButton(
            header,
            text="⏸  Pause",
            width=110,
            fg_color="#B45309",
            hover_color="#92400E",
            state="disabled",
            command=self._toggle_pause,
        )
        self.pause_button.pack(side="right", padx=(10, 0))
        self.start_button = ctk.CTkButton(header, text="▶  Start queries", width=160, command=self._start)
        self.start_button.pack(side="right")
        self.output_menu = ctk.CTkOptionMenu(
            header,
            values=list(OUTPUT_MODES),
            variable=self.output_mode,
            command=self._output_mode_changed,
            width=225,
        )
        self.output_menu.pack(side="right", padx=(10, 14))
        ctk.CTkLabel(header, text="Retrieval type").pack(side="right")

        if self.requires_api_key:
            self._build_authentication(main, row=1)

        tabs_row = 2 if self.requires_api_key else 1
        self.tabs = ctk.CTkTabview(main, height=420)
        self.tabs.grid(row=tabs_row, column=0, sticky="ew")
        existing = self.tabs.add("Existing CQL spreadsheet")
        generated = self.tabs.add("Generate CQLs")
        self._build_existing(existing)
        self._build_generated(generated)

        monitor = ctk.CTkFrame(main)
        monitor.grid(row=monitor_row, column=0, sticky="nsew", pady=(14, 0))
        monitor.grid_columnconfigure(0, weight=1)
        monitor.grid_rowconfigure(3, weight=1)
        top = ctk.CTkFrame(monitor, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 5))
        ctk.CTkLabel(top, text="Live run monitor", font=ctk.CTkFont(size=16, weight="bold")).pack(side="left")
        self.percent_label = ctk.CTkLabel(top, text="0%", font=ctk.CTkFont(weight="bold"))
        self.percent_label.pack(side="right")
        self.progress = ctk.CTkProgressBar(monitor, height=10)
        self.progress.grid(row=1, column=0, sticky="ew", padx=16)
        self.progress.set(0)
        self.current_label = ctk.CTkLabel(monitor, text="No query is running.", anchor="w",
                                          text_color=("#526070", "#94A3B8"))
        self.current_label.grid(row=2, column=0, sticky="ew", padx=16, pady=7)
        self.log_box = ctk.CTkTextbox(monitor, font=ctk.CTkFont(family="Consolas", size=12), wrap="word")
        self.log_box.grid(row=3, column=0, sticky="nsew", padx=12, pady=(0, 12))
        self.log_box.insert("end", "Ready. Choose an output type, configure the run, and select Start queries.\n")
        self.log_box.configure(state="disabled")

    def _build_authentication(self, parent, row: int) -> None:
        auth = ctk.CTkFrame(parent)
        auth.grid(row=row, column=0, sticky="ew", pady=(0, 12))
        auth.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(auth, text=f"{self.provider_name} API key").grid(
            row=0, column=0, padx=(16, 10), pady=10
        )
        self.api_key_entry = ctk.CTkEntry(
            auth,
            textvariable=self.api_key,
            show="•",
            placeholder_text="Paste your personal API key; it is kept only in memory",
        )
        self.api_key_entry.grid(row=0, column=1, sticky="ew", padx=(0, 10), pady=10)
        self.test_connection_button = ctk.CTkButton(
            auth,
            text="Test connection",
            width=130,
            command=self._test_connection,
        )
        self.test_connection_button.grid(row=0, column=2, padx=(0, 16), pady=10)

    def _selected_corpus(self) -> str:
        generated = self.tabs.get() == "Generate CQLs"
        variable = self.generated_corpus if generated else self.existing_corpus
        return variable.get().strip()

    def _test_connection(self) -> None:
        key = self.api_key.get().strip()
        corpus = self._selected_corpus()
        if not key:
            messagebox.showerror(self.app_name, f"Paste your {self.provider_name} API key first.")
            return
        if not corpus:
            messagebox.showerror(self.app_name, "Enter a corpus name first.")
            return
        if not self.corp_info_url:
            messagebox.showerror(self.app_name, "This provider has no connection-test endpoint.")
            return

        self.test_connection_button.configure(state="disabled", text="Testing…")

        def run_test() -> None:
            error = ""
            try:
                response = requests.get(
                    self.corp_info_url,
                    params={"corpname": corpus, "format": "json"},
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Accept": "application/json",
                        "User-Agent": f"Corpus-Querier/{APP_VERSION}",
                    },
                    timeout=30,
                )
                if response.status_code in {401, 403}:
                    raise QueryError(
                        "Authentication failed or this account cannot access "
                        f"corpus '{corpus}'."
                    )
                if response.status_code == 429:
                    raise QueryError("Sketch Engine rate limit reached (HTTP 429).")
                response.raise_for_status()
                data = response.json()
                if data.get("error"):
                    raise QueryError(str(data["error"]))
                if not isinstance(data, dict) or not data:
                    raise QueryError("The server returned an empty corpus description.")
            except Exception as exception:
                error = str(exception)

            def finish() -> None:
                self.test_connection_button.configure(
                    state="normal", text="Test connection"
                )
                if error:
                    messagebox.showerror(self.app_name, error)
                else:
                    messagebox.showinfo(
                        self.app_name,
                        f"Connection successful.\n\nCorpus '{corpus}' is accessible.",
                    )

            self.after(0, finish)

        threading.Thread(target=run_test, daemon=True).start()

    def _entry_row(self, parent, row, label, variable, browse=None, placeholder=""):
        ctk.CTkLabel(parent, text=label).grid(row=row, column=0, sticky="w", padx=(16, 10), pady=7)
        entry = ctk.CTkEntry(parent, textvariable=variable, placeholder_text=placeholder)
        entry.grid(row=row, column=1, sticky="ew", padx=(0, 8), pady=7)
        if browse:
            ctk.CTkButton(parent, text="Browse", width=78, command=browse).grid(row=row, column=2, padx=(0, 16), pady=7)
        return entry

    def _build_existing(self, tab) -> None:
        tab.grid_columnconfigure(1, weight=1)
        self.existing_input = ctk.StringVar()
        self.existing_output = ctk.StringVar()
        self.existing_corpus = ctk.StringVar(value=self.default_corpus)
        self.existing_columns = ctk.StringVar(value="A")
        self.existing_start = ctk.StringVar(value="1")
        self.existing_end = ctk.StringVar()
        self._entry_row(tab, 0, "Input Excel file", self.existing_input, lambda: self._choose_open(self.existing_input))
        self._entry_row(tab, 1, "Output Excel file", self.existing_output, lambda: self._choose_save(self.existing_output))
        ctk.CTkLabel(tab, text="Corpus").grid(row=2, column=0, sticky="w", padx=(16, 10), pady=7)
        ctk.CTkComboBox(tab, values=self.available_corpora, variable=self.existing_corpus).grid(row=2, column=1, sticky="ew", padx=(0, 8), pady=7)
        ranges = ctk.CTkFrame(tab, fg_color="transparent")
        ranges.grid(row=3, column=0, columnspan=3, sticky="ew", padx=16, pady=7)
        for i in range(6): ranges.grid_columnconfigure(i, weight=1 if i in {1, 3, 5} else 0)
        ctk.CTkLabel(ranges, text="CQL columns").grid(row=0, column=0, padx=(0, 8))
        ctk.CTkEntry(ranges, textvariable=self.existing_columns).grid(row=0, column=1, sticky="ew", padx=(0, 16))
        ctk.CTkLabel(ranges, text="Start row").grid(row=0, column=2, padx=(0, 8))
        ctk.CTkEntry(ranges, textvariable=self.existing_start, width=90).grid(row=0, column=3, sticky="ew", padx=(0, 16))
        ctk.CTkLabel(ranges, text="End row").grid(row=0, column=4, padx=(0, 8))
        ctk.CTkEntry(ranges, textvariable=self.existing_end, placeholder_text="Last row").grid(row=0, column=5, sticky="ew")
        self._build_advanced(tab, 4, "existing")

    def _build_generated(self, tab) -> None:
        tab.grid_columnconfigure(1, weight=1)
        tab.grid_rowconfigure(4, weight=1)
        self.word_source = ctk.StringVar(value="spreadsheet")
        self.generated_input = ctk.StringVar()
        self.generated_output = ctk.StringVar()
        self.generated_corpus = ctk.StringVar(value=self.default_corpus)
        self.word_column = ctk.StringVar(value="A")
        self.generated_start = ctk.StringVar(value="1")
        self.generated_end = ctk.StringVar()
        source = ctk.CTkSegmentedButton(tab, values=["Spreadsheet", "Type or paste words"], command=self._source_changed)
        source.grid(row=0, column=0, columnspan=3, sticky="ew", padx=16, pady=(10, 6))
        source.set("Spreadsheet")
        self.generated_file_label = ctk.CTkLabel(tab, text="Words Excel file")
        self.generated_file_label.grid(row=1, column=0, sticky="w", padx=(16, 10), pady=7)
        self.generated_input_entry = ctk.CTkEntry(tab, textvariable=self.generated_input)
        self.generated_input_entry.grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=7)
        self.generated_browse = ctk.CTkButton(tab, text="Browse", width=78, command=lambda: self._choose_open(self.generated_input))
        self.generated_browse.grid(row=1, column=2, padx=(0, 16), pady=7)
        self.words_box = ctk.CTkTextbox(tab, height=70)
        self.words_box.grid(row=2, column=0, columnspan=3, sticky="ew", padx=16, pady=7)
        self.words_box.insert("1.0", "čitati, učiti, putovati")
        self.words_box.grid_remove()
        details = ctk.CTkFrame(tab, fg_color="transparent")
        details.grid(row=3, column=0, columnspan=3, sticky="ew", padx=16, pady=5)
        for i in range(8): details.grid_columnconfigure(i, weight=1 if i in {1, 3, 5, 7} else 0)
        labels_vars = [("Word column", self.word_column), ("Start row", self.generated_start), ("End row", self.generated_end)]
        for n, (label, variable) in enumerate(labels_vars):
            ctk.CTkLabel(details, text=label).grid(row=0, column=n*2, padx=(0, 6) if n == 0 else (12, 6))
            ctk.CTkEntry(details, textvariable=variable, width=85, placeholder_text="Last" if n == 2 else "").grid(row=0, column=n*2+1, sticky="ew")
        self.word_details = details
        template_frame = ctk.CTkFrame(tab, fg_color="transparent")
        template_frame.grid(row=4, column=0, columnspan=3, sticky="nsew", padx=16, pady=5)
        template_frame.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(template_frame, text="CQL templates\n(one per line)", justify="left").grid(row=0, column=0, sticky="nw", padx=(0, 10))
        self.templates_box = ctk.CTkTextbox(template_frame, height=86, font=ctk.CTkFont(family="Consolas", size=12))
        self.templates_box.grid(row=0, column=1, sticky="ew")
        self.templates_box.insert(
            "1.0",
            '[lemma="{LEMMA}"]\n[lemma="{LEMMA}" & tag="Vmr3s"]',
        )
        lower = ctk.CTkFrame(tab, fg_color="transparent")
        lower.grid(row=5, column=0, columnspan=3, sticky="ew", padx=16, pady=(3, 8))
        lower.grid_columnconfigure(1, weight=1)
        lower.grid_columnconfigure(3, weight=1)
        ctk.CTkLabel(lower, text="Corpus").grid(row=0, column=0, padx=(0, 8))
        ctk.CTkComboBox(lower, values=self.available_corpora, variable=self.generated_corpus).grid(row=0, column=1, sticky="ew", padx=(0, 15))
        ctk.CTkLabel(lower, text="Output file").grid(row=0, column=2, padx=(0, 8))
        ctk.CTkEntry(lower, textvariable=self.generated_output).grid(row=0, column=3, sticky="ew", padx=(0, 8))
        ctk.CTkButton(lower, text="Browse", width=78, command=lambda: self._choose_save(self.generated_output)).grid(row=0, column=4)
        self._build_advanced(tab, 6, "generated")

    def _build_advanced(self, parent, row, prefix) -> None:
        frame = ctk.CTkFrame(parent, fg_color="transparent")
        frame.grid(row=row, column=0, columnspan=3, sticky="ew", padx=16, pady=(4, 10))
        variables = {
            "delay": ctk.StringVar(value="5"), "timeout": ctk.StringVar(value="30"),
            "attempts": ctk.StringVar(value="2"), "save": ctk.StringVar(value="25"),
            "limit_minute": ctk.StringVar(value=str(DEFAULT_REQUESTS_PER_MINUTE)),
            "limit_hour": ctk.StringVar(value=str(DEFAULT_REQUESTS_PER_HOUR)),
            "limit_day": ctk.StringVar(value=str(DEFAULT_REQUESTS_PER_DAY)),
            "min_frequency": ctk.StringVar(value=str(DEFAULT_MIN_FORM_FREQUENCY)),
            "case_sensitive": ctk.BooleanVar(value=True),
            "input_selection": ctk.StringVar(value="all"),
            "target_items": ctk.StringVar(value="100"),
            "seed": ctk.StringVar(value="1"),
            "lines_per_item": ctk.StringVar(value="1"),
            "minimum_hits": ctk.StringVar(value="1"),
            "sparse_policy": ctk.StringVar(value="keep"),
            "context_size": ctk.StringVar(value="40")}
        setattr(self, f"{prefix}_advanced", variables)
        for i, (label, key) in enumerate([("Delay (s)", "delay"), ("Timeout (s)", "timeout"),
                                           ("Attempts/query", "attempts"), ("Save every", "save")]):
            ctk.CTkLabel(frame, text=label, text_color=("#526070", "#94A3B8")).grid(row=0, column=i*2, padx=(0 if i == 0 else 14, 6))
            ctk.CTkEntry(frame, textvariable=variables[key], width=65).grid(row=0, column=i*2+1)
        ctk.CTkLabel(
            frame,
            text="Minimum attestations",
            text_color=("#526070", "#94A3B8"),
        ).grid(row=1, column=0, padx=(0, 6), pady=(10, 0), sticky="w")
        min_frequency_entry = ctk.CTkEntry(
            frame,
            textvariable=variables["min_frequency"],
            width=65,
        )
        min_frequency_entry.grid(row=1, column=1, pady=(10, 0), sticky="w")
        case_switch = ctk.CTkSwitch(
            frame,
            text="Capitalization matters",
            variable=variables["case_sensitive"],
            onvalue=True,
            offvalue=False,
        )
        case_switch.grid(row=1, column=2, columnspan=4, padx=(14, 0), pady=(10, 0), sticky="w")
        for i, (label, key) in enumerate(
            [
                ("Requests/min", "limit_minute"),
                ("Requests/hour", "limit_hour"),
                ("Requests/day", "limit_day"),
            ]
        ):
            ctk.CTkLabel(
                frame,
                text=label,
                text_color=("#526070", "#94A3B8"),
            ).grid(
                row=2,
                column=i * 2,
                padx=(0 if i == 0 else 14, 6),
                pady=(10, 0),
            )
            ctk.CTkEntry(
                frame,
                textvariable=variables[key],
                width=72,
            ).grid(row=2, column=i * 2 + 1, pady=(10, 0))
        ctk.CTkLabel(
            frame,
            text=(
                f"Warn at {RATE_LIMIT_WARNING_MARGIN} remaining · "
                f"pause at {RATE_LIMIT_PAUSE_MARGIN} remaining"
            ),
            text_color=("#526070", "#94A3B8"),
        ).grid(
            row=2,
            column=6,
            columnspan=2,
            padx=(14, 0),
            pady=(10, 0),
            sticky="w",
        )
        self.form_option_widgets.extend([min_frequency_entry, case_switch])
        sampling_labels = [
            ("Input selection", "input_selection", ["all", "random"]),
            ("Sample size", "target_items", None),
            ("Random seed", "seed", None),
            ("Lines/item", "lines_per_item", None),
            ("Minimum hits", "minimum_hits", None),
            ("Sparse items", "sparse_policy", ["keep", "replace", "exclude"]),
            ("Context", "context_size", None),
        ]
        for index, (label, key, values) in enumerate(sampling_labels):
            option_row = 3 + index // 4
            slot = index % 4
            column = slot * 2
            ctk.CTkLabel(frame, text=label, text_color=("#526070", "#94A3B8")).grid(
                row=option_row, column=column,
                padx=(0 if slot == 0 else 10, 5), pady=(10, 0)
            )
            widget = (
                ctk.CTkOptionMenu(frame, variable=variables[key], values=values, width=95)
                if values else ctk.CTkEntry(frame, textvariable=variables[key], width=62)
            )
            widget.grid(row=option_row, column=column + 1, pady=(10, 0))
            if index < 3:
                self.selection_option_widgets.append(widget)
            else:
                self.concordance_option_widgets.append(widget)
        self._output_mode_changed(self.output_mode.get())

    def _output_mode_changed(self, value: str) -> None:
        mode = OUTPUT_MODES.get(value)
        state = "normal" if mode in {"forms", "forms_frequencies", "total_forms_frequencies"} else "disabled"
        for widget in self.form_option_widgets:
            widget.configure(state=state)
        for widget in self.selection_option_widgets:
            widget.configure(state="normal")
        concordance_state = "normal" if mode == "concordance" else "disabled"
        for widget in self.concordance_option_widgets:
            widget.configure(state=concordance_state)

    def _source_changed(self, value: str) -> None:
        if value == "Spreadsheet":
            self.word_source.set("spreadsheet")
            self.words_box.grid_remove()
            self.generated_file_label.grid()
            self.generated_input_entry.grid()
            self.generated_browse.grid()
            self.word_details.grid()
        else:
            self.word_source.set("typed")
            self.generated_file_label.grid_remove()
            self.generated_input_entry.grid_remove()
            self.generated_browse.grid_remove()
            self.word_details.grid_remove()
            self.words_box.grid()

    def _choose_open(self, variable) -> None:
        path = filedialog.askopenfilename(filetypes=[("Excel workbooks", "*.xlsx"), ("All files", "*.*")])
        if path: variable.set(path)

    def _choose_save(self, variable) -> None:
        path = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel workbooks", "*.xlsx")])
        if path: variable.set(path)

    def _number(self, value: str, name: str, integer=False, optional=False):
        value = value.strip()
        if optional and not value: return None
        try: number = int(value) if integer else float(value)
        except ValueError: raise ValueError(f"{name} must be a number.")
        if number <= 0: raise ValueError(f"{name} must be greater than zero.")
        return number

    def _collect_config(self) -> JobConfig:
        generated = self.tabs.get() == "Generate CQLs"
        prefix = "generated" if generated else "existing"
        advanced = getattr(self, f"{prefix}_advanced")
        output = Path(getattr(self, f"{prefix}_output").get().strip().strip('"'))
        if not str(output).strip() or str(output) == ".": raise ValueError("Choose an output Excel file.")
        corpus = getattr(self, f"{prefix}_corpus").get().strip()
        if not corpus: raise ValueError("Enter a corpus name.")
        output_mode = OUTPUT_MODES.get(self.output_mode.get())
        if not output_mode: raise ValueError("Choose a valid output type.")
        api_key = self.api_key.get().strip()
        if self.requires_api_key and not api_key:
            raise ValueError(f"Enter your {self.provider_name} API key.")
        delay = self._number(advanced["delay"].get(), "Delay")
        timeout = self._number(advanced["timeout"].get(), "Timeout")
        attempts = self._number(advanced["attempts"].get(), "Attempts", True)
        save_interval = self._number(
            advanced["save"].get(), "Save interval", True
        )
        requests_per_minute = self._number(
            advanced["limit_minute"].get(), "Requests per minute", True
        )
        requests_per_hour = self._number(
            advanced["limit_hour"].get(), "Requests per hour", True
        )
        requests_per_day = self._number(
            advanced["limit_day"].get(), "Requests per day", True
        )
        for label, limit in (
            ("Requests per minute", requests_per_minute),
            ("Requests per hour", requests_per_hour),
            ("Requests per day", requests_per_day),
        ):
            if limit <= RATE_LIMIT_WARNING_MARGIN:
                raise ValueError(
                    f"{label} must be greater than "
                    f"{RATE_LIMIT_WARNING_MARGIN}."
                )
        provider_settings = (
            self.provider_name,
            api_key,
            self.view_url,
            self.freqs_url,
            self.synchronous_queries,
            requests_per_minute,
            requests_per_hour,
            requests_per_day,
            RATE_LIMIT_HISTORY_PATH,
            (
                f"{self.provider_name}:"
                f"{urllib.parse.urlparse(self.view_url).netloc}"
            ),
            self.allow_rate_limit_manual_override,
        )
        try:
            seed = int(advanced["seed"].get().strip())
        except ValueError as error:
            raise ValueError("Random seed must be an integer.") from error
        selection = advanced["input_selection"].get()
        sampling_kwargs = {
            "input_selection": selection,
            "target_items": self._number(
                advanced["target_items"].get(), "Sample size", True
            ) if selection == "random" else None,
            "random_seed": seed,
        }
        if output_mode == "concordance":
            sampling_kwargs.update({
                "lines_per_item": self._number(
                    advanced["lines_per_item"].get(), "Lines per item", True
                ),
                "minimum_hits": self._number(
                    advanced["minimum_hits"].get(), "Minimum hits", True
                ),
                "sparse_policy": advanced["sparse_policy"].get(),
                "context_size": self._number(
                    advanced["context_size"].get(), "Context size", True
                ),
            })
        if generated:
            input_text = self.generated_input.get().strip().strip('"')
            input_file = Path(input_text) if self.word_source.get() == "spreadsheet" else None
            if self.word_source.get() == "spreadsheet" and (not input_text or not input_file.exists()):
                raise ValueError("Choose a valid Excel file containing the words.")
            templates = [line.strip() for line in self.templates_box.get("1.0", "end").splitlines() if line.strip()]
            bad = [template for template in templates if not PLACEHOLDER_RE.search(template)]
            if bad: raise ValueError("Every template must contain {WORD} or {LEMMA}.")
            if output_mode == "concordance" and len(templates) != 1:
                raise ValueError(
                    "Concordance sampling currently requires exactly one CQL template."
                )
            start = self._number(self.generated_start.get(), "Start row", True) if self.word_source.get() == "spreadsheet" else 1
            end = self._number(self.generated_end.get(), "End row", True, True) if self.word_source.get() == "spreadsheet" else None
            return JobConfig("generated", input_file, output, corpus, [], start, end,
                             self.words_box.get("1.0", "end"), self.word_source.get(),
                             column_letter_to_index(self.word_column.get()), templates,
                             delay, timeout, attempts, save_interval,
                             self._number(advanced["min_frequency"].get(), "Minimum attestations", True),
                             advanced["case_sensitive"].get(), output_mode,
                             *provider_settings, **sampling_kwargs)
        input_text = self.existing_input.get().strip().strip('"')
        input_file = Path(input_text)
        if not input_text or not input_file.exists(): raise ValueError("Choose a valid input Excel file.")
        return JobConfig("existing", input_file, output, corpus, column_letters_to_indices(self.existing_columns.get()),
                         self._number(self.existing_start.get(), "Start row", True), self._number(self.existing_end.get(), "End row", True, True),
                         "", "spreadsheet", 0, [], delay,
                         timeout, attempts, save_interval,
                         self._number(advanced["min_frequency"].get(), "Minimum attestations", True),
                         advanced["case_sensitive"].get(), output_mode,
                         *provider_settings, **sampling_kwargs)

    def _start(self) -> None:
        try: config = self._collect_config()
        except Exception as error:
            messagebox.showerror(self.app_name, str(error)); return
        self.stop_event.clear()
        self.run_event.set()
        self.auto_pause_until = 0.0
        self.auto_pause_reason = ""
        self._reset_monitor()
        self._set_running(True)
        self.worker = QueryWorker(
            config,
            self.events,
            self.stop_event,
            self.run_event,
        )
        self.worker.start()

    def _toggle_pause(self) -> None:
        if not self.worker or not self.worker.is_alive():
            return
        if self.run_event.is_set():
            self.run_event.clear()
            self.pecking_bird.set_running(False)
            self.pause_button.configure(text="▶  Resume")
            self.status_pill.configure(
                text="●  PAUSING",
                fg_color=("#FEF3C7", "#4A3510"),
                text_color=("#92400E", "#FCD34D"),
            )
            self._append_log(
                "\nPause requested. The active request will finish; no new "
                "request will start until Resume is selected.\n"
            )
        else:
            automatic = self.auto_pause_until > 0
            automatic_reason = self.auto_pause_reason
            self.auto_pause_until = 0.0
            self.auto_pause_reason = ""
            self.run_event.set()
            self.pecking_bird.set_running(True)
            self.pause_button.configure(text="⏸  Pause")
            self.status_pill.configure(
                text="●  RUNNING",
                fg_color=("#DBEAFE", "#17345C"),
                text_color=("#1D4ED8", "#93C5FD"),
            )
            if automatic_reason == "rate_limit":
                if self.allow_rate_limit_manual_override:
                    message = (
                        "NoSketch rate-limit pause manually overridden. "
                        "Resuming immediately."
                    )
                else:
                    message = (
                        "Resume requested. The configured rate-limit reserve "
                        "will be checked before another request is sent."
                    )
            elif automatic:
                message = "Automatic safety pause interrupted by the user."
            else:
                message = "Run resumed."
            self._append_log(f"\n{message}\n")

    def _stop(self) -> None:
        self.stop_event.set()
        self.run_event.set()
        self.auto_pause_until = 0.0
        self.auto_pause_reason = ""
        self.pause_button.configure(state="disabled")
        self.status_pill.configure(text="●  STOPPING", fg_color=("#FEF3C7", "#4A3510"), text_color=("#92400E", "#FCD34D"))
        self._append_log("\nStop requested. The current request will finish, then results will be saved.\n")

    def _set_running(self, running: bool) -> None:
        self.pecking_bird.set_running(running)
        self.start_button.configure(state="disabled" if running else "normal")
        self.stop_button.configure(state="normal" if running else "disabled")
        self.pause_button.configure(
            state="normal" if running else "disabled",
            text="⏸  Pause",
        )
        self.output_menu.configure(state="disabled" if running else "normal")
        self.tabs.configure(state="disabled" if running else "normal")
        if self.requires_api_key:
            self.api_key_entry.configure(state="disabled" if running else "normal")
            self.test_connection_button.configure(
                state="disabled" if running else "normal"
            )
        if running:
            self.status_pill.configure(text="●  RUNNING", fg_color=("#DBEAFE", "#17345C"), text_color=("#1D4ED8", "#93C5FD"))
        else:
            self.run_event.set()
            self.auto_pause_until = 0.0
            self.auto_pause_reason = ""

    def _update_auto_pause_status(self) -> None:
        if self.auto_pause_until <= 0 or self.run_event.is_set():
            return
        remaining = max(0.0, self.auto_pause_until - time.time())
        if remaining <= 0:
            return
        self.status_pill.configure(text=f"●  AUTO-PAUSED · {format_duration(remaining)}")
        self.after(1000, self._update_auto_pause_status)

    def _reset_monitor(self) -> None:
        self.progress.set(0); self.percent_label.configure(text="0%")
        for key in ("total", "done", "failed"): self.summary_labels[key].configure(text="0")
        self.summary_labels["elapsed"].configure(text="—"); self.summary_labels["eta"].configure(text="—")
        self.log_box.configure(state="normal"); self.log_box.delete("1.0", "end"); self.log_box.configure(state="disabled")

    def _append_log(self, text: str) -> None:
        self.log_box.configure(state="normal"); self.log_box.insert("end", text + ("" if text.endswith("\n") else "\n"))
        self.log_box.see("end"); self.log_box.configure(state="disabled")

    def _poll_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log": self._append_log(payload["text"])
                elif kind == "started":
                    self.total = payload["total"]; self.summary_labels["total"].configure(text=f"{self.total:,}")
                elif kind == "current":
                    self.current_label.configure(text=f'{payload["position"]:,}/{self.total:,} · {payload["cell"]} · {payload["cql"]}')
                elif kind == "paused":
                    if self.auto_pause_until <= 0:
                        self.status_pill.configure(
                            text="●  PAUSED",
                            fg_color=("#FEF3C7", "#4A3510"),
                            text_color=("#92400E", "#FCD34D"),
                        )
                        self.current_label.configure(
                            text="Paused safely before the next network request."
                        )
                elif kind == "auto_paused":
                    self.auto_pause_until = payload["resume_at"]
                    self.auto_pause_reason = "failures"
                    self.pecking_bird.set_running(False)
                    self.pause_button.configure(text="▶  Resume")
                    self.current_label.configure(
                        text=(
                            f"Safety pause after {CONSECUTIVE_FAILURE_LIMIT} "
                            "consecutive failed queries."
                        )
                    )
                    self._update_auto_pause_status()
                elif kind == "auto_resumed":
                    self.auto_pause_until = 0.0
                    self.auto_pause_reason = ""
                    if self.run_event.is_set():
                        self.pecking_bird.set_running(True)
                        self.pause_button.configure(text="⏸  Pause")
                        self.status_pill.configure(
                            text="●  RUNNING",
                            fg_color=("#DBEAFE", "#17345C"),
                            text_color=("#1D4ED8", "#93C5FD"),
                        )
                elif kind == "rate_warning":
                    self.current_label.configure(
                        text=(
                            "Rate-limit warning · "
                            f'{payload["remaining"]:,} requests remain in '
                            f'the rolling {payload["window"]} window.'
                        )
                    )
                elif kind == "rate_paused":
                    self.auto_pause_until = payload["resume_at"]
                    self.auto_pause_reason = "rate_limit"
                    self.pecking_bird.set_running(False)
                    self.pause_button.configure(text="▶  Resume")
                    resume_text = datetime.fromtimestamp(
                        payload["resume_at"]
                    ).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
                    self.current_label.configure(
                        text=(
                            "Rate-limit safety pause · next safe check: "
                            f"{resume_text}."
                        )
                    )
                    self._update_auto_pause_status()
                elif kind == "rate_resumed":
                    self.auto_pause_until = 0.0
                    self.auto_pause_reason = ""
                    if self.run_event.is_set():
                        self.pecking_bird.set_running(True)
                        self.pause_button.configure(text="⏸  Pause")
                        self.status_pill.configure(
                            text="●  RUNNING",
                            fg_color=("#DBEAFE", "#17345C"),
                            text_color=("#1D4ED8", "#93C5FD"),
                        )
                elif kind == "progress":
                    ratio = payload["processed"] / payload["total"]
                    self.progress.set(ratio); self.percent_label.configure(text=f"{ratio:.0%}")
                    self.summary_labels["done"].configure(text=f'{payload["completed"]:,}')
                    self.summary_labels["failed"].configure(text=f'{payload["failed"]:,}')
                    self.summary_labels["elapsed"].configure(text=format_duration(payload["elapsed"]))
                    self.summary_labels["eta"].configure(text=format_duration(payload["eta"]))
                elif kind == "finished":
                    self._set_running(False)
                    status = "STOPPED · SAVED" if payload["stopped"] else "COMPLETE"
                    self.status_pill.configure(text=f"●  {status}", fg_color=("#D9F7E8", "#123D2B"), text_color=("#087443", "#6EE7B7"))
                    self.current_label.configure(text=f'Results saved to {payload["output"]}')
                    messagebox.showinfo(self.app_name, f'{status.title()}\n\nCompleted: {payload["completed"]:,}\nFailed: {payload["failed"]:,}\nElapsed: {format_duration(payload["elapsed"])}')
                elif kind == "fatal":
                    self._set_running(False)
                    self.status_pill.configure(text="●  ERROR", fg_color=("#FEE2E2", "#4A1515"), text_color=("#B91C1C", "#FCA5A5"))
                    self._append_log(f'\nFatal error: {payload["error"]}')
                    messagebox.showerror(self.app_name, payload["error"])
        except queue.Empty:
            pass
        self.after(100, self._poll_events)

    def _close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(self.app_name, "A run is active. Stop, save, and close when possible?"): return
            self.stop_event.set()
            self.run_event.set()
        self.api_key.set("")
        self.destroy()


if __name__ == "__main__":
    CorpusQuerierNoSketchApp().mainloop()

