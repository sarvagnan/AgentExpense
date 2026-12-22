"""Live expense backend. Run from this directory with uv run app.py."""

from collections import OrderedDict
from compression import zstd
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email.utils import formatdate, parsedate_to_datetime
from functools import cache, lru_cache
from gzip import compress
from hashlib import sha256
from itertools import count
import mimetypes
import re
import io
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import stat
from threading import Lock
import time
from typing import Literal
from urllib.parse import unquote, urlsplit

import anyio.to_thread
from fastapi import (
    FastAPI,
    HTTPException,
    Request,
    Response,
    UploadFile,
    File,
    Form,
    Body,
    Query,
)
from fastapi.responses import FileResponse, JSONResponse
from starlette.datastructures import Headers
from starlette.concurrency import run_in_threadpool
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.middleware.gzip import (
    DEFAULT_EXCLUDED_CONTENT_TYPES,
    GZipMiddleware,
    GZipResponder,
    IdentityResponder,
)
from starlette.middleware.trustedhost import TrustedHostMiddleware
import pypdfium2 as pdfium
import route_timing

from agent import now
from draft_time import client_context
from agent_gate import get_gate
from drafts import Drafts
from run_events import read_events
from settings import Settings, UPLOAD_FILE_BYTES
from dashboard_data import public_data
from ledger_manifest import (
    ACTIVATION,
    SQLITE_DATABASE,
    ManifestReadError,
    app_version,
    read_manifest,
    sqlite_identity,
)
from worker import Worker, draft_kind
from transactions import BalanceRefusal, ledger_lock
from ledger_lock import (
    LedgerLockTimeout,
    REQUEST_LOCK_WAIT,
    ledger_contended,
    ledger_read,
    request_deadline,
)
from ledger_writer import NEEDS_WRITER, supported
from save_progress import SaveProgress, observe_lock
from statements import Statements


def error_detail(exc):
    return getattr(exc, "refusal", None) or str(exc)


def etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    target = etag.strip().removeprefix("W/")
    for candidate in header.split(","):
        token = candidate.strip()
        if token == "*" or token.removeprefix("W/") == target:
            return True
    return False


def not_modified_since(header: str | None, mtime: float) -> bool:
    if not header:
        return False
    try:
        since = parsedate_to_datetime(header)
    except (TypeError, ValueError, OverflowError):
        return False
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    return int(mtime) <= int(since.timestamp())


def conditional_json(request, value, *, revision=None):
    # Live lists have independent changes outside their cached ledger data.
    # Fingerprint their final representation, including worker status and expiry.
    response = value if isinstance(value, Response) else None
    if revision is None:
        response = response if response is not None else JSONResponse(value)
        revision = sha256(response.body).hexdigest()
    tag = f'"{revision}"'
    headers = {"ETag": f"W/{tag}", "Cache-Control": "private, no-store"}
    if etag_matches(request.headers.get("if-none-match"), tag):
        return Response(status_code=304, headers=headers)
    if response is None:
        return JSONResponse(value, headers=headers)
    response.headers.update(headers)
    return response


MAX_FILES = 50
MAX_FILES_PER_REQUEST = 10
LOCK_WARNING_SECONDS = 60
API_READ_SLOTS = 16
API_WRITE_SLOTS = 8
API_TYPING_SLOTS = 4
API_COMMITTED_READ_SLOTS = 8
GZIP_MINIMUM_SIZE = 1024
COMMITTED_GET = re.compile(
    r"/api/(?:accounts/details|drafts|entries/[^/]+/retention|review(?:/details|/weekly|/sources/[^/]+)?"
    r"|settings/retention|statements|trash)"
)
FORMAT2_GET = re.compile(r"/api/(drafts|review(/details)?|statements|trash)")
TRUE_QUERY = {"1", "on", "t", "true", "y", "yes"}
RULES_QUEUE_WAIT = 8
TYPING_ROUTES = {
    "GET": re.compile(r"/api/(?:rules/match|drafts/[a-f0-9]{32})"),
    "POST": re.compile(r"/api/(?:add/interpret|drafts(?:/[a-f0-9]{32}/interpret)?)"),
    "PATCH": re.compile(r"/api/drafts/[a-f0-9]{32}"),
}
FORMATS = {
    "JPEG": (".jpg", "image/jpeg"),
    "PNG": (".png", "image/png"),
    "WEBP": (".webp", "image/webp"),
}


class SaveTime(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_time: str | None = None
    client_zone: str | None = None


class IntakeAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=100)
    kind: Literal["bank", "card"]


class IntakeChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["statement", "receipt"] | None = None
    account: str | None = Field(default=None, max_length=500)
    new_account: IntakeAccount | None = None


class Edit(SaveTime):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(default="", max_length=100_000)
    pieces: dict | None = None
    client_updated_at: int = Field(default=0, ge=0)
    declined_rules: list[str] = Field(default_factory=list, max_length=1000)
    file_choices: dict[str, IntakeChoice] = Field(
        default_factory=dict, max_length=MAX_FILES
    )

    @field_validator("declined_rules")
    @classmethod
    def valid_declines(cls, values):
        if len(set(values)) != len(values) or any(
            not re.fullmatch("[0-9a-f]{16}", value) for value in values
        ):
            raise ValueError("Declined rules must be unique rule IDs")
        return values


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: str = Field(default="", max_length=100_000)
    rule_choice: str | None = None
    prepared_choice: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")


class UnsentAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question_index: int = Field(ge=0)
    updated_at: int = Field(default=0, ge=0)
    answer: str = Field(max_length=100_000)


class CurrencyChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    currency: str = Field(pattern=r"^[A-Z]{3}$")


class AccountCurrencyChange(CurrencyChange):
    account: str = Field(min_length=1)


class NameChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)


class WeeklyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class WeeklySchedule(WeeklyRequest):
    enabled: bool = Field(strict=True)
    day: Literal[
        "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"
    ]


class WeeklyAction(WeeklyRequest):
    action: Literal["start", "retry", "retry-summary", "close-partial"]
    run_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class AccountCreate(CurrencyChange):
    kind: str
    name: str = Field(min_length=1, max_length=100)


class AccountSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str = Field(min_length=1, max_length=300)


class CurrencyAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: str | None = None
    rate: str | None = None
    estimate: bool = True


def sniff(data, filename=None):
    try:
        with Image.open(io.BytesIO(data)) as image:
            kind = FORMATS.get(image.format)
            image.verify()
            if kind:
                return kind
    except (OSError, ValueError, SyntaxError):
        pass
    if data.startswith(b"%PDF-"):
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted and not reader.decrypt(""):
                return ".pdf", "application/pdf"
            with pdfium.PdfDocument(data) as pdf:
                if len(pdf):
                    return ".pdf", "application/pdf"
        except Exception:
            pass
    suffix = Path(filename or "").suffix.lower()
    if suffix == ".csv":
        # The configured reader owns encoding and column validation. Exports may
        # use a legacy encoding or UTF-16; none is sent to an expense agent.
        return ".csv", "text/csv"
    if suffix == ".xlsx" and data.startswith(b"PK\x03\x04"):
        import zipfile

        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if (
                    "[Content_Types].xml" in archive.namelist()
                    and "xl/workbook.xml" in archive.namelist()
                ):
                    return (
                        ".xlsx",
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
        except zipfile.BadZipFile:
            pass
    if suffix == ".xls" and data.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
        return ".xls", "application/vnd.ms-excel"
    raise HTTPException(415, "Choose a valid photo, PDF, CSV or spreadsheet file")


# Format 3: an owner-message attachment draft stays editing while its message saves.
RESERVED = "This attachment is being saved with a review message"
# Format 3: routes that save one user action, and routes that change no ledger data.
FORMAT3_ROUTES = {
    "/api/payment-matches": "payment-match",
    "/api/settings/owner": "owner-settings",
    "/api/settings/name": "rename",
    "/api/settings/weekly-review": "weekly-schedule",
    "/api/settings/default-currency": "currency",
    "/api/accounts/currency": "currency",
    "/api/accounts": "add-account",
    "/api/setup/about": "first-run",
    "/api/setup/accounts": "first-run",
    "/api/setup/opening": "first-run",
    "/api/drafts": "add",
    "/api/review/actions": "review-action",
    "/api/review/weekly": "weekly-review",
    "/api/ledger-check/fix": "ledger-fix",
}
FIRST_RUN_IMPORT = "Statement import during setup is not available on format 3."
FORMAT3_REVIEW_ROUTE = re.compile(
    r"/api/review/(?:issues/[^/]+/(keep|answer|explain|retry|wait|resume|refresh)/[^/]+|(unattributed)/[^/]+)"
)
FORMAT3_DRAFT_ROUTE = re.compile(
    r"/api/drafts/([a-f0-9]{32})(?:/(save|hand-add|usual|bill|continue|interpret|answer|"
    r"unsent-answer|currency|approve-accounts|claim|hand-form|release|resolve-refusal|retry|"
    r"cancel-edit|receipt-choice|receipt-dismiss|"
    r"files(?:/[^/]+)?|uploads/[^/]+))?"
)
FORMAT3_EDIT_ROUTE = re.compile(
    r"/api/entries/[a-f0-9]{16}/(?:correction-form|corrections/[a-f0-9]{32})"
)
FORMAT3_STATEMENT_ROUTE = re.compile(
    r"/api/statements(?:/[a-f0-9]{32}/(?:unlock|account|mapping|retry|review|rows/[^/]+|"
    r"apply|cancel|keep)|/uploads/[a-f0-9]{32})?|/api/drafts/[a-f0-9]{32}/statements"
)
QUEUE_RETENTION_ROUTE = re.compile(
    r"/api/(?:drafts|statements)/[a-f0-9]{32}(/restore)?"
)
FORMAT3_READS = frozenset(
    {
        "/api/data-refresh",
        "/api/ledger-check/run",
        "/api/settings/retention-preview",
        "/api/add/interpret",
        "/api/review/import-preview",
    }
)


def parse_accept_encoding(headers) -> dict[str, float]:
    """Parse Accept-Encoding header(s) into {coding: q} with strict q=0 rejection."""
    qualities: dict[str, float] = {}
    for value in headers.getlist("accept-encoding"):
        for item in value.split(","):
            name, *parameters = item.lower().split(";")
            name = name.strip()
            if not name:
                continue
            q = 1.0
            for parameter in parameters:
                key, sep, raw_q = parameter.partition("=")
                if sep and key.strip() == "q":
                    try:
                        parsed = float(raw_q.strip())
                    except ValueError:
                        q = 0.0
                    else:
                        q = parsed if 0.0 < parsed <= 1.0 else 0.0
            if name in qualities:
                if qualities[name] == 0.0 or q == 0.0:
                    qualities[name] = 0.0
                else:
                    qualities[name] = max(qualities[name], q)
            else:
                qualities[name] = q
    return qualities


def negotiate_encoding(
    headers,
    supported: tuple[str, ...],
    *,
    wildcard: tuple[str, ...] = ("gzip",),
) -> str | None:
    """Pick the highest-q acceptable encoding from `supported` (tie-break by order)."""
    qualities = parse_accept_encoding(headers)
    if not qualities:
        return None
    star = qualities.get("*", 0.0)
    best: str | None = None
    best_q = 0.0
    for encoding in supported:
        if encoding in qualities:
            q = qualities[encoding]
        elif encoding in wildcard:
            q = star
        else:
            q = 0.0
        if q > best_q:
            best = encoding
            best_q = q
    return best


def accepts_gzip(headers):
    return negotiate_encoding(headers, ("gzip",)) == "gzip"


def static_file_response(
    request: Request,
    target: Path,
    *,
    cache_control: str | None = None,
    media_type: str | None = None,
    precompressed: bool = False,
    vary_encoding: bool = False,
) -> Response:
    try:
        st = target.stat()
    except OSError:
        raise HTTPException(404) from None
    if not stat.S_ISREG(st.st_mode):
        raise HTTPException(404)

    base_tag = sha256(
        f"{st.st_dev}-{st.st_ino}-{st.st_ctime_ns}-{st.st_mtime_ns}-{st.st_size}".encode()
    ).hexdigest()[:16]
    served_path = target
    served_stat = st
    encoding: str | None = None
    etag = f'"{base_tag}"'

    if precompressed:
        parent_resolved = target.parent.resolve()
        candidates: dict[str, tuple[Path, os.stat_result, str]] = {}
        for enc, suffix, tag_suffix in (
            ("br", ".br", "-br"),
            ("gzip", ".gz", "-gz"),
        ):
            sidecar = target.with_name(target.name + suffix)
            try:
                if sidecar.is_symlink() and not sidecar.resolve().is_relative_to(
                    parent_resolved
                ):
                    continue
                sidecar_stat = sidecar.stat()
            except OSError:
                continue
            if (
                stat.S_ISREG(sidecar_stat.st_mode)
                and sidecar_stat.st_mtime_ns >= st.st_mtime_ns
            ):
                candidates[enc] = (sidecar, sidecar_stat, tag_suffix)
        if candidates:
            chosen = negotiate_encoding(request.headers, tuple(candidates))
            if chosen is not None:
                served_path, served_stat, tag_suffix = candidates[chosen]
                encoding = chosen
                sidecar_tag = sha256(
                    f"{base_tag}-{served_stat.st_dev}-{served_stat.st_ino}-{served_stat.st_ctime_ns}-{served_stat.st_mtime_ns}-{served_stat.st_size}".encode()
                ).hexdigest()[:16]
                etag = f'"{sidecar_tag}{tag_suffix}"'

    headers: dict[str, str] = {
        "ETag": etag,
        "Last-Modified": formatdate(st.st_mtime, usegmt=True),
    }
    if cache_control:
        headers["Cache-Control"] = cache_control
    if precompressed or vary_encoding:
        headers["Vary"] = "Accept-Encoding"

    if_none_match = request.headers.get("if-none-match")
    if if_none_match is not None:
        if etag_matches(if_none_match, etag):
            return Response(status_code=304, headers=headers)
    elif not_modified_since(request.headers.get("if-modified-since"), st.st_mtime):
        return Response(status_code=304, headers=headers)

    if encoding is not None:
        headers["Content-Encoding"] = encoding

    resolved_media_type = (
        media_type or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    )
    return FileResponse(
        served_path,
        headers=headers,
        media_type=resolved_media_type,
        stat_result=served_stat,
    )


THUMBNAIL_MAX_SIDE = 320


def accepts_webp(request: Request) -> bool:
    accept = request.headers.get("accept", "").lower()
    if "image/webp" not in accept:
        return False
    for item in accept.split(","):
        media, *params = item.split(";")
        if media.strip() != "image/webp":
            continue
        q = 1.0
        for param in params:
            key, sep, raw = param.partition("=")
            if sep and key.strip() == "q":
                try:
                    q = float(raw.strip())
                except ValueError:
                    q = 0.0
        if q > 0.0:
            return True
    return False


@lru_cache(maxsize=64)
def _encode_thumbnail(
    path_str: str,
    dev: int,
    ino: int,
    ctime_ns: int,
    mtime_ns: int,
    size: int,
    fmt: str,
) -> bytes | None:
    try:
        with Image.open(path_str) as opened:
            img = ImageOps.exif_transpose(opened)
            try:
                img.thumbnail(
                    (THUMBNAIL_MAX_SIDE, THUMBNAIL_MAX_SIDE),
                    Image.Resampling.LANCZOS,
                )
                out = io.BytesIO()
                has_alpha = img.mode in ("RGBA", "LA") or (
                    img.mode == "P" and "transparency" in img.info
                )
                if fmt == "JPEG":
                    if has_alpha:
                        rgba = img.convert("RGBA")
                        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
                        canvas.paste(rgba, mask=rgba.getchannel("A"))
                        canvas.save(out, format="JPEG", quality=80)
                    else:
                        rgb = img if img.mode == "RGB" else img.convert("RGB")
                        rgb.save(out, format="JPEG", quality=80)
                else:
                    if has_alpha:
                        encoded_img = img if img.mode == "RGBA" else img.convert("RGBA")
                    else:
                        encoded_img = img if img.mode == "RGB" else img.convert("RGB")
                    encoded_img.save(out, format="WEBP", quality=75, method=4)
            finally:
                if img is not opened:
                    img.close()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    data = out.getvalue()
    if not data or len(data) >= size:
        return None
    return data


def thumbnail_response(
    request: Request,
    path: Path,
    media_type: str | None,
    *,
    cache_control: str,
) -> Response | None:
    if not media_type or not media_type.startswith("image/"):
        return None
    try:
        st = path.stat()
    except OSError:
        raise HTTPException(404) from None
    if not stat.S_ISREG(st.st_mode):
        raise HTTPException(404)

    if accepts_webp(request):
        fmt, out_media_type = "WEBP", "image/webp"
    else:
        fmt, out_media_type = "JPEG", "image/jpeg"

    tag = sha256(
        f"{st.st_dev}-{st.st_ino}-{st.st_ctime_ns}-{st.st_mtime_ns}-{st.st_size}-thumb{THUMBNAIL_MAX_SIDE}-{fmt}".encode()
    ).hexdigest()[:16]
    etag = f'"{tag}"'
    headers = {
        "ETag": etag,
        "Cache-Control": cache_control,
        "Vary": "Accept",
    }
    if etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)

    data = _encode_thumbnail(
        str(path),
        st.st_dev,
        st.st_ino,
        st.st_ctime_ns,
        st.st_mtime_ns,
        st.st_size,
        fmt,
    )
    if data is None:
        return None
    if request.method == "HEAD":
        return Response(
            b"",
            media_type=out_media_type,
            headers={**headers, "Content-Length": str(len(data))},
        )
    return Response(data, media_type=out_media_type, headers=headers)


class ZstdResponder(IdentityResponder):
    content_encoding = "zstd"

    def __init__(
        self,
        app,
        minimum_size: int,
        level: int = 6,
        *,
        thread_minimum_size: int = 128 * 1024,
        exclude_content_types: tuple[str, ...] = DEFAULT_EXCLUDED_CONTENT_TYPES,
    ) -> None:
        super().__init__(app, minimum_size, exclude_content_types=exclude_content_types)
        self.level = level
        self.thread_minimum_size = thread_minimum_size
        self._compressor: zstd.ZstdCompressor | None = None

    @property
    def compressor(self) -> zstd.ZstdCompressor:
        if self._compressor is None:
            self._compressor = zstd.ZstdCompressor(level=self.level)
        return self._compressor

    async def apply_compression(self, body: bytes, *, more_body: bool) -> bytes:
        if len(body) >= self.thread_minimum_size:
            return await anyio.to_thread.run_sync(self._compress_body, body, more_body)
        return self._compress_body(body, more_body)

    def _compress_body(self, body: bytes, more_body: bool) -> bytes:
        if more_body:
            return self.compressor.compress(body) + self.compressor.flush(
                zstd.ZstdCompressor.FLUSH_BLOCK
            )
        if self._compressor is None:
            return zstd.compress(body, level=self.level)
        return self.compressor.compress(body) + self.compressor.flush()


class DashboardGZipMiddleware(GZipMiddleware):
    def __init__(
        self,
        app,
        minimum_size: int = 500,
        compresslevel: int = 6,
        zstd_level: int = 6,
        thread_minimum_size: int = 128 * 1024,
        *,
        exclude_content_types: tuple[str, ...] = DEFAULT_EXCLUDED_CONTENT_TYPES,
    ) -> None:
        super().__init__(
            app,
            minimum_size=minimum_size,
            compresslevel=compresslevel,
            thread_minimum_size=thread_minimum_size,
            exclude_content_types=exclude_content_types,
        )
        self.zstd_level = zstd_level

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].endswith((".gz", ".br")):
            await self.app(scope, receive, send)
            return
        encoding = negotiate_encoding(Headers(scope=scope), ("zstd", "gzip"))
        if encoding == "zstd":
            responder = ZstdResponder(
                self.app,
                self.minimum_size,
                level=self.zstd_level,
                thread_minimum_size=self.thread_minimum_size,
                exclude_content_types=self.exclude_content_types,
            )
        elif encoding == "gzip":
            responder = GZipResponder(
                self.app,
                self.minimum_size,
                compresslevel=self.compresslevel,
                thread_minimum_size=self.thread_minimum_size,
                exclude_content_types=self.exclude_content_types,
            )
        else:
            responder = IdentityResponder(
                self.app,
                self.minimum_size,
                exclude_content_types=self.exclude_content_types,
            )
        await responder(scope, receive, send)


def create_app(
    settings=None, *, start_worker=True, review_clock=None, agent_clock=None
):
    settings = settings or Settings.from_env()
    active_sqlite = bool(sqlite_identity(settings.ledger))
    if not active_sqlite:
        read_manifest(settings.ledger)
    from format3_server import read_settings

    def committed_reader():
        return read_settings(settings) if active_sqlite else nullcontext(settings)

    def settings_write(write, *args, **kwargs):
        if active_sqlite:
            return worker.call(
                lambda: write(settings, *args, **kwargs), kind="settings"
            )
        return write(settings, *args, **kwargs)

    import save_timing

    save_timing.configure_log()
    drafts = Drafts(settings.ledger, clock=agent_clock)
    worker = Worker(settings, drafts)
    worker.active_sqlite = active_sqlite
    from retention_service import RETENTION_ACTIONS, Retention

    retention = Retention(settings, drafts, agent_clock)
    worker.retention = retention
    statements = Statements(settings)
    retention.statements = statements
    worker.statements = statements
    if agent_clock:
        worker.pause.clock = agent_clock
    statements.agent_pause = worker.pause
    gate = get_gate(settings)
    reviewer = settings.for_role("review")
    review_gate = get_gate(reviewer)
    if agent_clock:
        worker.review_pause.clock = agent_clock
    from update_notice import UpdateNotice

    update_notice = UpdateNotice(settings)
    worker.update_notice = update_notice
    from ledger_check import LedgerCheck

    ledger_check = LedgerCheck(settings)
    ledger_check.drafts = drafts
    worker.ledger_check = statements.ledger_check = ledger_check
    ledger_check.on_finished = lambda: worker.wake.set()
    from save_service import SaveService
    from data_refresh import DataRefresh
    from core_reads import (
        SqliteReads,
        core_loader,
        core_status,
        read_live,
        sqlite_backend,
    )
    from read_cache import (
        ReadCache,
        audit_signature,
        committed_inputs,
        ledger_signature,
        live_then_committed,
        main_commit,
        TYPING_PATHS,
        typing_signature,
        typing_stamp,
    )
    from audit import records
    from store import (
        check_document,
        entries,
        file_signature,
        load_readonly,
        read_json,
    )

    def trash_signature(root):
        trash_path = root / "data/trash.json"
        paths = [root / "ledger.json", *([trash_path] if trash_path.exists() else [])]
        return file_signature(paths)

    def statement_metadata_signature(root):
        return file_signature(
            [root / "data/accounts.json", root / "data/card-statements.json"]
        )

    saves, data_refresh = SaveService(settings), DataRefresh(settings)
    progress = SaveProgress(drafts, statements, data_refresh.status)
    drafts.save_progress = statements.save_progress = progress
    data_refresh.on_publication = lambda: progress.notify("data")
    rules_cache = ReadCache(settings.ledger, signature=ledger_signature)
    review_cache = ReadCache(
        settings.ledger,
        signature=lambda root: (ledger_signature(root), retention.history.head),
    )
    review_details_cache = OrderedDict()
    review_details_lock = Lock()
    receipt_audit_cache = ReadCache(settings.ledger, signature=audit_signature)
    queue_review_cache = ReadCache(settings.ledger)
    retention_cache = ReadCache(settings.ledger)
    rule_match_cache = ReadCache(settings.ledger, signature=typing_signature)
    from_entry_cache = ReadCache(settings.ledger)
    empty_typing = (
        ([], {}, {"defaultCurrency": None}),
        None,
        dict(stamp=None, fresh=False),
    )
    account_details_cache = ReadCache(settings.ledger)
    core_cache = ReadCache(settings.ledger)
    sqlite_reads = SqliteReads(settings.ledger)
    setup_cache = ReadCache(settings.ledger)
    statement_metadata_cache = ReadCache(
        settings.ledger, signature=statement_metadata_signature
    )
    trash_cache = ReadCache(settings.ledger, signature=trash_signature)
    edit_status_cache = ReadCache(settings.ledger)
    last_answers = {}
    answers_lock = Lock()
    captures = count(time.time_ns() // 1000)

    @lru_cache(maxsize=16)
    def encode_snapshot(body, stale):
        if stale:
            body = body[:-1] + (b"," if body != b"{}" else b"") + b'"fresh":false}'
        encoded = {}
        if len(body) >= GZIP_MINIMUM_SIZE:
            encoded["zstd"] = zstd.compress(body, level=6)
            encoded["gzip"] = compress(body, compresslevel=6)
        return body, encoded, sha256(body).hexdigest()

    def snapshot_response(request, body, revision=None, *, stale=False):
        body, encoded, tag = encode_snapshot(body, stale)
        headers = {}
        if encoded:
            headers["Vary"] = "Accept-Encoding"
            encoding = negotiate_encoding(request.headers, ("zstd", "gzip"))
            if encoding:
                body = encoded[encoding]
                headers["Content-Encoding"] = encoding
        value = Response(body, media_type="application/json", headers=headers)
        return conditional_json(request, value, revision=revision or tag)

    def remember_snapshot(request, ticket, value):
        key = request.state.snapshot_key
        with answers_lock:
            if ticket > last_answers.get(key, (-1,))[0]:
                last_answers[key] = ticket, time.monotonic(), value

    @contextmanager
    def capture_snapshot(request, *, allow_stale=True):
        key = getattr(request.state, "snapshot_key", None)
        previous = last_answers.get(key) if allow_stale else None
        with ExitStack() as lease:
            if key is None:
                yield None, None
                return
            locked = None
            if previous is not None and time.monotonic() - previous[1] < 60:
                try:
                    lease.enter_context(ledger_read(settings.ledger, blocking=False))
                    locked = lease
                except BlockingIOError:
                    root = settings.ledger
                    if (
                        not (root / ACTIVATION / "pending").exists()
                        and not (root / SQLITE_DATABASE).exists()
                    ):
                        route_timing.cache_lookup(True)
                        yield None, last_answers[key][2]
                        return
            request.state.capture = next(captures)
            try:
                check_format()
            except (ValueError, OSError) as exc:
                raise HTTPException(409, str(exc)) from exc
            yield locked, None

    def snapshot_reply(request, value, *, revision=None, conditional=True):
        if (ticket := getattr(request.state, "capture", None)) is not None:
            previous = last_answers.get(request.state.snapshot_key)
            if revision and previous and revision == previous[2][0]:
                body = previous[2][1]
            else:
                body = JSONResponse(value).body
            remember_snapshot(request, ticket, (revision, body))
            if conditional:
                return snapshot_response(request, body, revision)
            return Response(body, media_type="application/json")
        if not conditional:
            return value
        return conditional_json(request, value, revision=revision)

    lock_seen_at = None
    # Leave AnyIO threads available for static responses and unrelated work.
    read_slots = asyncio.Semaphore(API_READ_SLOTS)
    committed_slots = asyncio.Semaphore(API_COMMITTED_READ_SLOTS)
    write_slots = asyncio.Semaphore(API_WRITE_SLOTS)
    typing_slots = asyncio.Semaphore(API_TYPING_SLOTS)
    rules_slot = asyncio.Semaphore(1)
    rules_burst = {"readers": 0, "failures": 0}
    rules_warmer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rules-warm")
    warm_lock = Lock()
    warming, closing = None, False
    failed_warmups = {}

    def rules_clock():
        return agent_clock() if agent_clock else datetime.now().astimezone()

    def rebuild_rules():
        data_refresh.wait_before_warm()
        if closing:
            return
        at = rules_clock()
        with request_deadline.set(time.monotonic() + REQUEST_LOCK_WAIT):
            for cache, day, build in (
                (rule_match_cache, None, lambda: build_typing(blocking=True)),
                (rules_cache, at.date().isoformat(), lambda: build_rules(at)),
            ):
                wanted = None
                try:
                    wanted = day, cache.signature(settings.ledger)
                    if not warm_failed(cache, day, wanted):
                        build()
                        failed_warmups.pop(cache, None)
                except (BlockingIOError, LedgerLockTimeout):
                    pass  # A later read or maintenance tick can retry.
                except Exception:
                    if wanted is not None:
                        failed_warmups[cache] = wanted, time.monotonic() + 1
                    logging.getLogger(__name__).exception("Rules warmup failed")

    def warm_rules():
        nonlocal warming
        with warm_lock:
            if not closing and (warming is None or warming.done()):
                try:
                    warming = rules_warmer.submit(rebuild_rules)
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Could not start Rules warmup"
                    )

    def warm_failed(cache, day, wanted=None, *, cooldown=True):
        return (
            (failure := failed_warmups.get(cache)) is not None
            and (cache is rules_cache or not cooldown or time.monotonic() < failure[1])
            and failure[0] == (wanted or (day, cache.signature(settings.ledger)))
        )

    async def monitor_lock():
        nonlocal lock_seen_at
        last_day = rules_clock().date().isoformat()
        while True:
            try:
                if ledger_contended(settings.ledger):
                    lock_seen_at = lock_seen_at or time.monotonic()
                else:
                    lock_seen_at = None
                    day = rules_clock().date().isoformat()
                    if day != last_day or any(
                        cache.latest
                        and not cache.hit(key, lambda _: True)
                        and not warm_failed(cache, key)
                        for cache, key in ((rules_cache, day), (rule_match_cache, None))
                    ):
                        warm_rules()
                    last_day = day
            except Exception:
                logging.getLogger(__name__).exception("Rules maintenance check failed")
            await asyncio.sleep(1)

    @asynccontextmanager
    async def lifespan(app):
        progress.loop = asyncio.get_running_loop()
        nonlocal closing
        from corrections import recover_pending

        *_, status = core_status(app_version(), active_sqlite=active_sqlite)
        logging.getLogger("uvicorn.error").info("Rust core %s", status)
        if active_sqlite and start_worker:
            worker.start()
        elif active_sqlite:
            from format3_server import initialize

            initialize(
                settings.ledger, drafts, retention=retention, statements=statements
            )
        elif not start_worker:
            recover_pending(settings, drafts)
        drafts.purge()
        if not active_sqlite:
            saves.start()
        data_refresh.start()
        data_refresh.warm_rules = warm_rules
        gate.start()
        if start_worker and not active_sqlite:
            worker.start()
        # hledger's background second check: one check now, then after each commit.
        ledger_check.start()
        monitor = asyncio.create_task(monitor_lock())
        try:
            yield
        finally:
            progress.close()
            with warm_lock:
                closing = True
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
            gate.close()
            ledger_check.close()
            if start_worker:
                worker.close()
            data_refresh.close()
            rules_warmer.shutdown(wait=True)
            saves.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.retention = retention
    app.state.settings, app.state.drafts, app.state.worker = settings, drafts, worker
    app.state.statements = statements
    app.state.agent_gate, app.state.review_gate = gate, review_gate
    app.state.update_notice = update_notice
    app.state.ledger_check = ledger_check
    app.state.saves, app.state.data_refresh = saves, data_refresh

    @app.get("/api/data-status")
    def data_status():
        return data_refresh.status()

    @app.get("/api/save-progress")
    async def save_progress(request: Request, cursor: str = ""):
        targets = request.query_params.getlist("target")
        return await progress.wait(request.receive, targets, cursor)

    @app.post("/api/data-refresh")
    def retry_data():
        try:
            return data_refresh.retry()
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/data/{generation}/{name}")
    def data_generation(generation: str, name: str, request: Request):
        if not re.fullmatch(r"[0-9a-f]{32}", generation) or name not in (
            "dashboard.json.gz",
            "pending-transactions.json.gz",
            "fuel-log.json.gz",
            "add-patterns.json.gz",
        ):
            raise HTTPException(404)
        generation_root = data_refresh.folder / generation
        folder = generation_root / "public/data"
        gz_path = folder / name
        br_path = folder / (name.removesuffix(".gz") + ".br")
        vary = (
            "Accept-Encoding, X-Dashboard-Wire"
            if name == "dashboard.json.gz"
            else "Accept-Encoding"
        )
        canonical_v1 = (
            generation_root / "app/data/dashboard.json"
            if name == "dashboard.json.gz"
            and request.headers.get("x-dashboard-wire", "").strip() != "2"
            else None
        )
        if canonical_v1 is not None and gz_path.is_file() and canonical_v1.is_file():
            etag = f'"{generation}-{name}-v1"'
            headers = {
                "Cache-Control": "private, max-age=31536000, immutable",
                "ETag": etag,
                "Vary": vary,
            }
            if etag_matches(request.headers.get("if-none-match"), etag):
                return Response(status_code=304, headers=headers)
            try:
                raw = canonical_v1.read_bytes()
            except FileNotFoundError:
                raise HTTPException(404) from None
            return Response(
                compress(raw, compresslevel=6),
                media_type="application/gzip",
                headers=headers,
            )
        use_br = (
            name.endswith(".json.gz")
            and negotiate_encoding(request.headers, ("br",), wildcard=()) == "br"
            and br_path.is_file()
        )
        if not use_br and not gz_path.is_file():
            raise HTTPException(404)
        etag = f'"{generation}-{name}-br"' if use_br else f'"{generation}-{name}"'
        headers = {
            "Cache-Control": "private, max-age=31536000, immutable",
            "ETag": etag,
            "Vary": vary,
        }
        if etag_matches(request.headers.get("if-none-match"), etag):
            return Response(status_code=304, headers=headers)
        if use_br:
            try:
                content = br_path.read_bytes()
            except FileNotFoundError:
                pass
            else:
                return Response(
                    content,
                    media_type="application/json; charset=utf-8",
                    headers={**headers, "Content-Encoding": "br"},
                )
        try:
            content = gz_path.read_bytes()
        except FileNotFoundError:
            raise HTTPException(404) from None
        headers["ETag"] = f'"{generation}-{name}"'
        return Response(
            content,
            media_type="application/gzip",
            headers=headers,
        )

    app.add_middleware(
        DashboardGZipMiddleware, minimum_size=GZIP_MINIMUM_SIZE, compresslevel=6
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.hosts))

    @app.exception_handler(LedgerLockTimeout)
    async def ledger_busy(request, _exc):
        read = request.method in ("GET", "HEAD", "OPTIONS")
        message = (
            "The ledger is busy; this page will retry."
            if read
            else "The ledger is busy. Try this action again."
        )
        return JSONResponse(
            {"detail": message},
            status_code=503 if read else 409,
            headers={"Retry-After": str(REQUEST_LOCK_WAIT)},
        )

    def rules_busy(detail="Rules are busy. Try again shortly."):
        return JSONResponse({"detail": detail}, status_code=503)

    async def rules_reply(request, call_next, cached, *, stale=False):
        route_timing.cache_lookup(not stale)
        request.state.rules_reply = cached[2], stale
        return await call_next(request)

    async def read_rules(request, call_next, arrived, at, failed):
        nonlocal rules_burst
        day = at.date().isoformat()
        if failed:
            if (previous := rules_cache.latest) and ledger_contended(settings.ledger):
                return await rules_reply(request, call_next, previous, stale=True)
            return rules_busy(
                "Rules could not refresh. Check the ledger or restart the server."
            )
        if previous := rules_cache.latest:
            if latest := rules_cache.hit(day, lambda _: True):
                return await rules_reply(request, call_next, latest)
            warm_rules()
            return await rules_reply(request, call_next, previous, stale=True)
        request.state.rules_at = at
        burst = rules_burst
        burst["readers"] += 1
        try:
            try:
                await asyncio.wait_for(
                    rules_slot.acquire(), arrived + RULES_QUEUE_WAIT - time.monotonic()
                )
            except TimeoutError:
                return rules_busy()
            try:
                if await request.is_disconnected():
                    return Response(status_code=499)
                if burst is not rules_burst:
                    return rules_busy()
                token = request_deadline.set(time.monotonic() + REQUEST_LOCK_WAIT)
                try:
                    response = await call_next(request)
                except Exception:
                    logging.getLogger(__name__).exception("Rules projection failed")
                    response = rules_busy()
                finally:
                    request_deadline.reset(token)
                burst["failures"] = (
                    burst["failures"] + 1 if response.status_code >= 500 else 0
                )
                if burst["failures"] >= 2:
                    rules_burst = {"readers": 0, "failures": 0}
                    return rules_busy()
                return response
            finally:
                rules_slot.release()
        finally:
            burst["readers"] -= 1
            if not burst["readers"]:
                burst["failures"] = 0

    def check_format(transient=False):
        root = settings.ledger
        live_sqlite = bool(sqlite_identity(root, transient_manifest=transient))
        if live_sqlite != active_sqlite:
            raise ValueError("The ledger format changed. Restart the dashboard server.")
        if not active_sqlite:
            read_manifest(root, transient=transient)

    @app.middleware("http")
    async def access(request: Request, call_next):
        arrived = time.monotonic()
        if request.method == "POST":
            save_timing.request_started.set(time.perf_counter())
        # Accept both direct base-prefixed requests and Tailscale's stripped paths.
        base = settings.base_path.rstrip("/")
        path = request.scope["path"]
        decoded = path
        for _ in range(5):
            further = unquote(decoded)
            if further == decoded:
                break
            decoded = further
        if "\\" in decoded or ".." in decoded.split("/") or "\x00" in decoded:
            return JSONResponse({"detail": "Invalid path"}, status_code=400)
        if base and (path == base or path.startswith(base + "/")):
            request.scope["path"] = path[len(base) :] or "/"
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if (
                not settings.dev
                and request.headers.get("tailscale-user-login")
                not in settings.allowed_logins
            ):
                return JSONResponse(
                    {"detail": "An allowed Tailscale login is required"},
                    status_code=403,
                )
            origin = request.headers.get("origin")
            if origin:
                try:
                    parsed = urlsplit(origin)
                    valid = (
                        parsed.scheme in ("http", "https")
                        and parsed.hostname in settings.hosts
                        and parsed.username is None
                        and parsed.password is None
                        and parsed.path in ("", "/")
                        and not parsed.query
                        and not parsed.fragment
                    )
                except ValueError:
                    valid = False
                if not valid:
                    return JSONResponse({"detail": "Foreign Origin"}, status_code=403)
        endpoint = request.scope["path"]
        if (
            not endpoint.startswith("/api/")
            or endpoint in ("/api/health", "/api/data-status", "/api/save-progress")
            or endpoint.startswith("/api/data/")
        ):
            return await call_next(request)
        if not active_sqlite and request.method == "GET":
            params = request.query_params
            review = params.get("include_review", "").lower() in TRUE_QUERY
            if FORMAT2_GET.fullmatch(endpoint) and (
                endpoint != "/api/drafts" or review
            ):
                from review import parse_extra_ids

                if endpoint != "/api/review/details" or not parse_extra_ids(
                    params.get("ids")
                ):
                    summary = params.get("summary", "").lower() in TRUE_QUERY
                    request.state.snapshot_key = endpoint, summary
        match_route = request.method == "GET" and endpoint == "/api/rules/match"
        rules_route = request.method == "GET" and endpoint == "/api/rules"
        at = rules_clock() if rules_route else None
        try:
            if (
                at is not None
                and not active_sqlite
                and (previous := rules_cache.latest)
                and ledger_contended(settings.ledger)
            ):
                try:
                    check_format(transient=True)
                except ManifestReadError:
                    if (settings.ledger / SQLITE_DATABASE).exists():
                        raise
                    hit = None
                else:
                    try:
                        hit = rules_cache.hit(at.date().isoformat(), lambda _: True)
                    except (ValueError, OSError):
                        hit = None
                return await rules_reply(
                    request, call_next, hit or previous, stale=hit is None
                )
            if getattr(request.state, "snapshot_key", None) is None:
                check_format(match_route)
            failed = at is not None and warm_failed(rules_cache, at.date().isoformat())
        except (ValueError, OSError) as exc:
            if endpoint == "/api/add/interpret" and isinstance(
                exc, (json.JSONDecodeError, OSError)
            ):
                return await call_next(request)
            if (
                isinstance(exc, ManifestReadError)
                and not active_sqlite
                and not (settings.ledger / SQLITE_DATABASE).exists()
            ):
                return JSONResponse(match_reply("", None, None, empty_typing))
            return JSONResponse({"detail": str(exc)}, status_code=409)
        reading = request.method in ("GET", "HEAD", "OPTIONS")
        if active_sqlite and not reading:
            # Format 3 opens complete actions (ledger_writer.ACTIONS); the retention route checks its body's action.
            retention_route = re.fullmatch(
                r"/api/retention/operations/[a-f0-9]{32}", endpoint
            )
            action = FORMAT3_ROUTES.get(endpoint)
            if re.fullmatch(r"/api/rules/operations/[a-f0-9]{32}", endpoint):
                action = "rules"
            if FORMAT3_EDIT_ROUTE.fullmatch(endpoint):
                action = "edit"
            if review_route := FORMAT3_REVIEW_ROUTE.fullmatch(endpoint):
                action = (
                    "attribute"
                    if review_route[2]
                    else {"keep": "keep"}.get(review_route[1], "owner-message")
                )
            if FORMAT3_STATEMENT_ROUTE.fullmatch(endpoint):
                action = "statement-apply"
            queue_route = QUEUE_RETENTION_ROUTE.fullmatch(endpoint)
            if queue_route and request.method == (
                "POST" if queue_route[1] else "DELETE"
            ):
                action = "queue-restore" if queue_route[1] else "queue-discard"
            elif draft_route := FORMAT3_DRAFT_ROUTE.fullmatch(endpoint):
                identity, suffix = draft_route.groups()
                if suffix or request.method == "PATCH":
                    action = (
                        "receipt-details"
                        if suffix in ("receipt-choice", "receipt-dismiss")
                        else suffix
                        if suffix
                        in ("hand-add", "usual", "bill", "continue", "cancel-edit")
                        else "add"
                    )
                    try:
                        item = await run_in_threadpool(
                            drafts.get,
                            identity,
                            include_discarded=True,
                            release_expired_claim=False,
                        )
                    except FileNotFoundError:
                        pass
                    else:
                        if not supported(draft_kind(item), True):
                            action = None
            # `fixture_control` is set only by the disposable browser-test host, for its own controls.
            if not (
                endpoint in FORMAT3_READS
                or retention_route
                or supported(action, True)
                or request.scope.get("fixture_control")
            ):
                # First-run statement import stays on format 2: activation waits for setup.
                detail = (
                    FIRST_RUN_IMPORT
                    if endpoint.startswith("/api/setup/")
                    else NEEDS_WRITER
                )
                return JSONResponse({"detail": detail}, status_code=409)
        typing_route = TYPING_ROUTES.get(request.method)
        if at is not None:
            return await read_rules(request, call_next, arrived, at, failed)
        if active_sqlite and (
            (reading and COMMITTED_GET.fullmatch(endpoint))
            or endpoint == "/api/settings/retention-preview"
        ):
            # These reads can use WAL even while all ordinary read slots wait on exports.
            async with committed_slots:
                return await call_next(request)
        if typing_route and typing_route.fullmatch(endpoint):
            # Autosave and hints wait independently of checked writes and polling.
            api_slots = typing_slots
            await api_slots.acquire()
            deadline = time.monotonic() + REQUEST_LOCK_WAIT
        else:
            api_slots = read_slots if reading else write_slots
            deadline = time.monotonic() + REQUEST_LOCK_WAIT
            try:
                await asyncio.wait_for(api_slots.acquire(), REQUEST_LOCK_WAIT)
            except TimeoutError:
                if not reading:
                    return JSONResponse(
                        {
                            "detail": "Too many actions are waiting. Try this action again."
                        },
                        status_code=409,
                    )
                return await ledger_busy(request, None)
        key = request.headers.get("x-save-attempt", "")
        target = (
            "write/" + key
            if not reading and re.fullmatch(r"[a-f0-9]{32}", key)
            else None
        )
        try:
            with request_deadline.set(deadline), observe_lock(progress, target):
                return await call_next(request)
        finally:
            api_slots.release()

    def get(identity, **kwargs):
        try:
            return drafts.get(identity, **kwargs)
        except (FileNotFoundError, ValueError):
            raise HTTPException(404, "Unknown item")

    def require(draft, *states):
        if active_sqlite and draft.get("discard_requested"):
            raise HTTPException(409, "This item is waiting to move to Trash")
        if draft.get("intake_complete"):
            raise HTTPException(409, "This submission is already in Queue")
        if draft.get("claim"):
            raise HTTPException(409, "Another page is finishing this item")
        if draft.get("reserved_op"):
            raise HTTPException(409, RESERVED)
        if draft["state"] not in states:
            raise HTTPException(
                409, f"Item is {draft['state']}; expected {', '.join(states)}"
            )

    def queue(draft, proposal=None):
        draft.pop("refusal", None)
        draft.pop("prepared_choices", None)
        draft.update(
            state="queued",
            save_attempt=now(),
            queued_at=(draft.get("queued_at") or now())
            if draft.get("usual_payment") or draft.get("bill_request")
            else now(),
            error=None,
            waiting=None,
            proposal=proposal,
            answer_failures=0,
            consecutive_timeouts=0,
        )
        drafts.put(draft)
        drafts.save_requests[draft["id"]] = save_timing.queued()
        worker.wake.set()
        return public(draft)

    def public(draft, receipt_lines=None):
        result = dict(draft)
        # The unprocessed pair is a worker checkpoint, never a displayed entry.
        if "first" in ((result.get("proposal") or {}).get("entry") or {}):
            result.pop("proposal", None)
        for key in ("cancel_snapshot", "intake_receipts", "payment_attachments"):
            result.pop(key, None)
        if draft["state"] == "failed" and not draft.get("finished_by"):
            result["receipt_passwords_needed"] = [
                f["id"] for f in drafts.locked_receipts(draft)
            ]
        if isinstance(result.get("result"), dict) and result["result"].get("commit_id"):
            result["result"] = data_refresh.result(result["result"])
        if result.get("claim"):
            result["claim"] = {"expires_at": result["claim"]["expires_at"]}
        result["agent_pause"] = worker.pause.status()
        if isinstance(result.get("result"), dict) and result["result"].get("audit_id"):
            if receipt_lines is None:
                # Mutation routes often still hold drafts.mutex here. Only the
                # list/read routes enrich responses from a ledger-locked audit
                # snapshot, after releasing drafts (ledger → drafts → statements).
                return result
            if receipt_lines is not False:
                line = next(
                    (
                        r
                        for r in receipt_lines
                        if r["id"] == result["result"]["audit_id"]
                    ),
                    None,
                )
                if line and result["result"].get("resume_rules"):
                    answered = {
                        r.get("rule_id")
                        for r in receipt_lines
                        if r["kind"] == "rule"
                        and r["rule_action"] in ("kept", "resumed")
                        and r["time"] >= line["time"]
                    }
                    result["result"]["resume_rules"] = [
                        r
                        for r in result["result"]["resume_rules"]
                        if r["id"] not in answered
                    ]
        return result

    def committed_audit():
        return receipt_audit_cache.committed(
            lambda _, documents, rows, *history: rows, paths=[], audit=True
        )

    def receipt_rows(values, *, locked=False):
        if not any(
            isinstance(d.get("result"), dict)
            and d["result"].get("audit_id")
            and d["result"].get("resume_rules")
            for d in values
        ):
            return False

        try:
            return (
                committed_audit()
                if active_sqlite
                else receipt_audit_cache.get(
                    lambda: records(settings.ledger), locked=locked
                )
            )
        except LedgerLockTimeout:
            return False

    def public_many(values, receipt_lines=None):
        values = list(values)
        if receipt_lines is None:
            receipt_lines = receipt_rows(values)
        return [public(d, receipt_lines=receipt_lines) for d in values]

    def build_rules(at):
        from rules_service import compact_snapshot, snapshot
        import store as store_module

        root = settings.ledger

        def pin():
            if active_sqlite:
                revision, documents, audit, *_ = committed_inputs(root, audit=True)
                stamp = typing_stamp(root, documents=documents)
                return revision, (stamp, documents, audit)
            cached_docs = None
            with ledger_read(root):
                paths = store_module.store_paths(root)
                files = file_signature(paths + [root / "ledger.json"])
                metadata = file_signature(store_module.settings_paths(root))
                audit = audit_signature(root)
                manifest = read_manifest(root)
                lines = records(root)
                stamp = typing_stamp(root, typing_signature(root))
                if getattr(store_module, "_store_unpatched", lambda: False)():
                    key = (root, root.resolve())
                    try:
                        sig = store_module._readonly_signature(root, paths)
                    except OSError:
                        sig = None
                    if sig is not None:
                        with store_module._READONLY_LOCK:
                            hit = store_module._READONLY_CACHE.get(key)
                            if hit is not None and hit[0] == sig:
                                cached_docs = hit[1]
                raw = (
                    {path: path.read_bytes() for path, *_ in files}
                    if cached_docs is None
                    else None
                )
            models = store_module.ledger_models(root)
            if metadata != file_signature(store_module.settings_paths(root)):
                raise BlockingIOError("Rules settings changed during capture")
            store_stamp = (models, files)
            if cached_docs is None:
                return (store_stamp, audit), (
                    stamp,
                    None,
                    manifest,
                    lines,
                    raw,
                    models,
                )
            return (store_stamp, audit), (
                stamp,
                cached_docs,
                manifest,
                lines,
                None,
                None,
            )

        def project(pinned):
            if active_sqlite:
                stamp, documents, lines = pinned
                manifest = documents[root / "ledger.json"]
            else:
                stamp, documents, manifest, lines, raw, models = pinned
                if documents is None:
                    manifest = read_manifest(root, raw=raw.pop(root / "ledger.json"))
                    documents = {
                        path: read_json(path, raw=body) for path, body in raw.items()
                    }
                    store_module.validate(
                        documents, root, manifest=manifest, models=models
                    )
            payload = dict(
                snapshot(settings, clock=lambda: at, inputs=(documents, lines)),
                stamp=stamp,
                projection=next(captures),
                defaultCurrency=manifest["defaultCurrency"],
            )
            return (
                JSONResponse(payload).body,
                JSONResponse(compact_snapshot(payload)).body,
            )

        return rules_cache.snapshot(project, key=at.date().isoformat(), pin=pin)

    @app.get("/api/rules")
    async def list_rules(request: Request, compact: bool = False):
        if (reply := getattr(request.state, "rules_reply", None)) is not None:
            bodies, stale = reply
            return snapshot_response(request, bodies[1 if compact else 0], stale=stale)
        day, captured, bodies = await run_in_threadpool(
            build_rules, request.state.rules_at
        )
        try:
            stale = (
                day != rules_clock().date().isoformat()
                or captured != rules_cache.signature(settings.ledger)
            )
        except (ValueError, OSError):
            stale = True
        return snapshot_response(request, bodies[1 if compact else 0], stale=stale)

    def build_typing(*, blocking):
        from recurring import match_index
        from rules_service import read_match_inputs

        root = settings.ledger

        def pin():
            if active_sqlite:
                revision, documents, *_ = committed_inputs(root, paths=TYPING_PATHS)
                return revision, documents
            with ledger_read(root, blocking=blocking):
                stamp = typing_signature(root)
                inputs = tuple((root / path).read_bytes() for path in TYPING_PATHS)
                if stamp != typing_signature(root):
                    raise BlockingIOError("Typing inputs changed during capture")
            return stamp, inputs

        def project(inputs):
            stamp = None
            if active_sqlite:
                stamp = typing_stamp(root, documents=inputs)
                forecast, accounts, manifest = (
                    inputs[root / path] for path in TYPING_PATHS
                )
                inputs = forecast, accounts["accounts"], manifest
            else:
                inputs = read_match_inputs(root, raw=inputs)
            return inputs, match_index(*inputs[:2]), stamp

        return rule_match_cache.snapshot(project, pin=pin, blocking=blocking)

    def typing_projection():
        root = settings.ledger
        previous = rule_match_cache.latest
        authority = {}
        if previous is None:
            try:
                latest = build_typing(blocking=False)
            except (BlockingIOError, FileNotFoundError, json.JSONDecodeError):
                return empty_typing
        else:
            latest = rule_match_cache.hit(None, lambda _: True)
            if latest is None:
                if active_sqlite or not ledger_contended(root):
                    if warm_failed(rule_match_cache, None, cooldown=False):
                        authority["retry_error"] = (
                            "Suggestions could not refresh. Retrying shortly."
                        )
                    if not warm_failed(rule_match_cache, None):
                        warm_rules()
                latest = previous
                authority["fresh"] = False
        _, signature, (inputs, index, stamp) = latest
        authority["stamp"] = stamp or typing_stamp(root, signature)
        return inputs, index, authority

    def match_reply(text, day, currency, projection):
        from rules_service import match

        inputs, index, authority = projection
        return dict(match(text, day, currency, inputs=inputs, index=index), **authority)

    @app.get("/api/rules/match")
    def match_rules(
        text: str = "", today: str | None = None, currency: str | None = None
    ):
        try:
            return match_reply(text, today, currency, typing_projection())
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/rules/from-entry/{identity}")
    def rule_from_entry(identity: str):
        from rules_service import from_entry, today, new_id

        def allocate(view):
            allocated = new_id(set())
            while view.contains_id(allocated):
                allocated = new_id(set())
            return allocated

        def build_index():
            docs = load_readonly(settings.ledger)
            by_id = {e["id"]: e for e in entries(docs)}
            used = {
                item["id"]
                for value in docs.values()
                if isinstance(value, list)
                for item in value
            }
            return docs, by_id, used

        try:
            if active_sqlite:
                with committed_reader() as reader:
                    result = from_entry(reader, identity)
            elif backend := sqlite_backend():
                result = sqlite_reads.read(
                    backend,
                    lambda view: sqlite_reads.rule(
                        view, identity, allocate(view), today()
                    ),
                    lambda: from_entry(settings, identity),
                )
            elif core_loader():
                result = read_live(
                    core_cache,
                    lambda view: view.rule_from_entry_json(
                        identity, allocate(view), today()
                    ),
                    lambda: from_entry(settings, identity),
                )
            else:
                docs, by_id, used = from_entry_cache.get(build_index)
                result = from_entry(
                    settings, identity, documents=docs, by_id=by_id, used=used
                )
            return (
                Response(result, media_type="application/json")
                if isinstance(result, bytes)
                else result
            )
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/payment-matches")
    def payment_matches(target: str = "", issue: str = "", payment: str = ""):
        from payment_matches import preview

        try:
            return preview(settings, target, issue, payment)
        except ValueError as exc:
            raise HTTPException(409, error_detail(exc)) from exc

    @app.post("/api/payment-matches")
    def save_match(body: dict):
        from payment_matches import apply

        try:
            return worker.call(lambda: apply(settings, body), kind="payment-match")
        except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
            raise HTTPException(409, error_detail(exc)) from exc

    @app.post("/api/rules/operations/{identity}")
    def rule_operation(identity: str, body: dict):
        from rules_service import operate

        try:
            return worker.call(
                lambda: operate(settings, identity, body, clock=agent_clock),
                kind="rule-" + str(body.get("action")),
            )
        except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
            raise HTTPException(409, error_detail(exc)) from exc

    def rule_payment_files(draft, body, accepted):
        from add_intake import validate_payment_files

        if draft.get(accepted):
            return None
        if not body.get("stamp") or not body.get("version"):
            raise ValueError("This page is out of date. Reload it to save.")
        return validate_payment_files(settings, drafts, draft, body)

    @app.post("/api/drafts/{identity}/bill")
    def save_bill(identity: str, body: dict):
        from rules_service import queue_bill, AmountCheck
        from ledger_lock import ledger_lock

        with ledger_lock(settings.ledger), drafts.mutex:
            draft = get(identity)
            try:
                attachments = rule_payment_files(draft, body, "bill_request")
                queue_bill(settings, drafts, draft, body, attachments=attachments)
            except AmountCheck as exc:
                raise HTTPException(
                    409, dict(kind="amount_check", **exc.check)
                ) from exc
            except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                raise HTTPException(409, error_detail(exc)) from exc
            worker.wake.set()
            return public(draft)

    @app.post("/api/drafts/{identity}/usual")
    def usual_payment(identity: str, body: dict):
        from rules_service import queue_usual, AmountCheck
        from ledger_lock import ledger_lock

        with ledger_lock(settings.ledger), drafts.mutex:
            draft = get(identity)
            try:
                attachments = rule_payment_files(draft, body, "usual_payment")
                queue_usual(settings, drafts, draft, body, attachments=attachments)
            except AmountCheck as exc:
                raise HTTPException(
                    409, dict(kind="amount_check", **exc.check)
                ) from exc
            except BalanceRefusal:
                worker.wake.set()
                return public(draft)
            except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                raise HTTPException(409, error_detail(exc)) from exc
            if draft["state"] == "queued":
                drafts.save_requests.setdefault(identity, save_timing.queued())
            worker.wake.set()
            return public(draft)

    @app.post("/api/entries/{entry_id}/correction-form")
    def correction_form(entry_id: str, body: dict | None = None):
        from corrections import open_form

        if body and set(body) != {"review_issue_id", "review_suggestion_id"}:
            raise HTTPException(422, "Supply the review issue and suggestion IDs")
        try:
            return public(open_form(settings, drafts, entry_id, review=body))
        except (ValueError, TypeError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/entries/{entry_id}/corrections/{operation_id}")
    def correct_entry(entry_id: str, operation_id: str, body: dict):
        from corrections import apply
        from ledger_lock import ledger_lock

        identity = body.get("draft_id")
        marked = False
        if identity:
            with ledger_lock(settings.ledger), drafts.mutex:
                try:
                    draft = drafts.get(identity)
                except FileNotFoundError:
                    if not active_sqlite:
                        raise HTTPException(
                            409,
                            "This edit was cancelled; open the saved entry to start again",
                        )
                    # A format 3 receipt can outlive the edit draft.
                else:
                    if active_sqlite and (pending := draft.get("correction_save")):
                        if pending != operation_id:
                            raise HTTPException(
                                409,
                                "Save has started; check its result before saving again",
                            )
                    elif draft["state"] != "added":
                        draft["correction_save"] = operation_id
                        drafts.put(draft)
                        marked = True
        projections = []
        defer = projections.append if worker.thread else None
        try:
            return worker.call(
                lambda: apply(
                    settings, entry_id, operation_id, body, drafts=drafts, defer=defer
                ),
                kind="edit",
                after_reply=projections,
            )
        except (
            ValueError,
            TypeError,
            KeyError,
            ArithmeticError,
            FileNotFoundError,
            LedgerLockTimeout,
        ) as exc:
            if identity and (marked or not active_sqlite):
                with drafts.mutex:
                    try:
                        draft = drafts.get(identity)
                        if (
                            draft.get("correction_save") == operation_id
                            and draft["state"] != "added"
                        ):
                            draft.pop("correction_save", None)
                            drafts.put(draft)
                    except FileNotFoundError:
                        pass
            if isinstance(exc, LedgerLockTimeout):
                raise
            raise HTTPException(
                409,
                "This edit was cancelled; open the saved entry to start again"
                if isinstance(exc, FileNotFoundError)
                else error_detail(exc),
            ) from exc

    @app.post("/api/drafts/{identity}/receipt-choice")
    def receipt_choice(identity: str, body: dict):
        from receipts import ReceiptEditRequired, choose

        draft = get(identity)
        try:
            return public(
                worker.call(
                    lambda: choose(
                        settings, drafts, draft, body.get("choice"), body.get("version")
                    ),
                    kind="receipt-choice",
                )
            )
        except BalanceRefusal as exc:
            with drafts.mutex:
                latest = get(identity)
                latest["receipt_reading"]["refusal"] = exc.refusal
                drafts.put(latest)
                return public(latest)
        except ReceiptEditRequired as exc:
            raise HTTPException(
                409, dict(kind="receipt_edit_required", message=str(exc))
            ) from exc
        except (
            ValueError,
            TypeError,
            KeyError,
            ArithmeticError,
            FileNotFoundError,
        ) as exc:
            raise HTTPException(409, error_detail(exc)) from exc

    @app.get("/api/health")
    async def health(request: Request):
        held = int(time.monotonic() - lock_seen_at) if lock_seen_at is not None else 0
        return conditional_json(
            request,
            {
                "ok": True,
                "base_path": settings.base_path,
                "worker": bool(worker.thread and worker.thread.is_alive()),
                "agent": get_gate(settings.active_primary()).status(),
                "agent_pause": worker.pause.status(),
                "data": data_refresh.status(),
                "ledger_lock": {"held_seconds": held}
                if lock_seen_at is not None and held >= LOCK_WARNING_SECONDS
                else None,
            },
        )

    @app.get("/api/update")
    def update_status(request: Request):
        # Reading the notice never contacts the remote; the worker checks at most daily.
        return conditional_json(request, update_notice.status())

    @app.get("/api/ledger-check")
    def ledger_check_status(request: Request):
        # Reading never starts a check; the background check records its own result.
        return conditional_json(request, ledger_check.status())

    @app.post("/api/ledger-check/run")
    def ledger_check_again():
        """Check again: check the latest commit now and answer with the result."""
        if not ledger_check.request("check again"):
            raise HTTPException(
                409, "hledger isn’t installed, so there is no second check to run."
            )
        # One request waits for the result; others (more tabs, a script) answer at once with
        # checking: true and see the result in the poll, so they never hold the server's threads.
        if ledger_check.again_mutex.acquire(blocking=False):
            try:
                ledger_check.wait_idle(timeout=120)
            finally:
                ledger_check.again_mutex.release()
        return ledger_check.status()

    @app.post("/api/ledger-check/fix", status_code=201)
    def ledger_check_fix():
        """Ask the agent to fix it: a correction draft the agent fills and the person saves."""
        try:
            draft = ledger_check.fix(drafts, worker)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return public(draft)

    @app.get("/api/agent-status")
    def agent_status(request: Request):
        # Reading status must never start a check or run an agent.
        from settings import profile_selection

        profiles = settings.profile_snapshot().available_profiles
        selection = profile_selection(settings.ledger, profiles)
        selector = "EXPENSES_AGENT" if os.environ.get("EXPENSES_AGENT") else "ADAPTER"
        overrides = [
            key
            for key in (selector, "EXPENSES_AGENT_MODEL", "EXPENSES_AGENT_EFFORT")
            if os.environ.get(key)
        ]
        return conditional_json(
            request,
            {
                **worker.pause.details(selection, profiles),
                "agent_pause": worker.pause.status(),
                "profile_overrides": overrides,
                "reviewer": {
                    **worker.review_pause.details(selection, profiles),
                    "inherited": settings.review_profile is None and not selection[0],
                    "agent_pause": worker.review_pause.status(),
                },
            },
        )

    from owner_settings import install as install_owner_settings

    install_owner_settings(app, settings, committed_reader, settings_write)

    @app.get("/api/settings")
    def committed_settings(account: str | None = None):
        from currency_settings import current_settings

        try:
            if active_sqlite:
                from currency_settings import account_details

                with committed_reader() as reader:
                    manifest = read_manifest(reader.ledger)
                    result = dict(
                        name=manifest["name"],
                        currency=manifest["defaultCurrency"],
                        commit_id=reader.ledger.name,
                    )
                    if account:
                        result.update(
                            account=account,
                            account_currency=account_details(reader, account)[
                                "currency"
                            ],
                        )
                    return result
            return current_settings(settings, account)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/settings/name")
    def ledger_name(body: NameChange):
        from currency_settings import update_name

        try:
            return settings_write(update_name, body.name)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/settings/weekly-review")
    def weekly_schedule(body: WeeklySchedule):
        from currency_settings import update_weekly_review

        def apply():
            result = update_weekly_review(
                settings, body.enabled, body.day, body.request_id, worker.weekly.today
            )
            worker.weekly.reschedule(invalidate=True)
            return result

        try:
            return worker.call(apply, kind="weekly-review-schedule")
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/accounts/details")
    def account_details_read(request: Request, account: str):
        from currency_settings import account_details

        def build():
            return read_live(
                core_cache,
                lambda snapshot: snapshot.account_details_json(account),
                lambda: account_details(settings, account),
                locked=True,
            )

        try:
            if active_sqlite:
                result = account_details_cache.committed(
                    lambda _, documents, *history: account_details(
                        settings, account, documents=documents
                    ),
                    key=account,
                )
            elif backend := sqlite_backend():
                result = sqlite_reads.read(
                    backend,
                    lambda view: sqlite_reads.account(view, account),
                    lambda: account_details(settings, account),
                )
            else:
                result = account_details_cache.get(build, key=account)
            return conditional_json(
                request,
                Response(result, media_type="application/json")
                if isinstance(result, bytes)
                else result,
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/settings/default-currency")
    def default_currency(body: CurrencyChange):
        from currency_settings import update_currency

        try:
            return settings_write(update_currency, body.currency)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/accounts/currency")
    def account_currency_change(body: AccountCurrencyChange):
        from currency_settings import update_currency

        try:
            return settings_write(update_currency, body.currency, body.account)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/accounts", status_code=201)
    def account_create(body: AccountCreate):
        from currency_settings import create_account

        try:
            return settings_write(create_account, body.kind, body.name, body.currency)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/setup")
    def first_run_status():
        from first_run import status

        if active_sqlite:
            with committed_reader() as reader:
                return status(reader)
        return setup_cache.get(lambda: status(settings))

    @app.post("/api/setup/about")
    def first_run_about(body: dict = Body(...)):
        from first_run import save_about

        try:
            return settings_write(save_about, body.get("name"), body.get("currency"))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/setup/accounts", status_code=201)
    def first_run_account(body: dict = Body(...)):
        from first_run import add_account

        try:
            return settings_write(
                add_account, body.get("kind"), body.get("label"), body.get("currency")
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/setup/opening")
    def first_run_opening(body: dict = Body(...)):
        from first_run import save_opening

        try:
            return settings_write(
                save_opening,
                body.get("start"),
                body.get("accounts"),
                operation_id=body.get("operation_id"),
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/setup/operations/{identity}")
    def first_run_operation(identity: str):
        from currency_settings import setup_operation

        try:
            result = setup_operation(settings, identity)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        if result is None:
            return dict(committed=False)
        return result

    @app.post("/api/setup/statements/{identity}/account")
    def first_run_statement_account(identity: str, body: AccountSelection):
        from first_run import require_fresh

        statement_get(identity)
        try:
            require_fresh(settings.ledger)
            session = statements.assign(identity, body.account, first_run=True)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        worker.wake.set()
        return session

    @app.post("/api/setup/import", status_code=202)
    def first_run_import(body: dict = Body(...)):
        from first_run import require_fresh

        identities = body.get("sessions")
        if not isinstance(identities, list) or not all(
            isinstance(i, str) for i in identities
        ):
            raise HTTPException(422, "Choose the read statements to import.")
        sessions = [statement_get(identity) for identity in identities]
        if sessions and all(
            session.get("first_run") and session["state"] in ("applying", "applied")
            for session in sessions
        ):
            return dict(sessions=sessions)
        try:
            require_fresh(settings.ledger)
            queued = statements.first_run_import(identities)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        worker.wake.set()
        return dict(sessions=queued)

    def review_snapshot(request, fields=None, extra_ids=()):
        from review import timed_snapshot

        at = review_clock() if review_clock else datetime.now(timezone.utc)

        def usable(value):
            _, start, end = value
            return (start is None or start <= at) and (end is None or at < end)

        if active_sqlite:
            sqlite_key = (
                at.astimezone().date(),
                settings.base_path,
                drafts.review_generation,
            )

            def build(committed_rev, documents, rows, *history):
                result, start, end = timed_snapshot(
                    settings.ledger,
                    at,
                    base=settings.base_path,
                    pending=drafts.pending_purchase,
                    documents=documents,
                    lines=rows,
                )
                base_rev = sha256(
                    repr((sqlite_key, committed_rev, start, end)).encode()
                ).hexdigest()[:16]

                @cache
                def details():
                    raw = JSONResponse({**result, "snapshot_revision": base_rev}).body
                    encoded = {}
                    if len(raw) >= GZIP_MINIMUM_SIZE:
                        encoded["zstd"] = zstd.compress(raw, level=6)
                        encoded["gzip"] = compress(raw, compresslevel=6)
                    return raw, encoded, sha256(raw).hexdigest()

                return (result, details), start, end

            (result, details), _, _ = review_cache.committed(
                build,
                key=sqlite_key,
                usable=usable,
                audit=True,
            )
            if fields is not None:
                return conditional_json(
                    request, {field: result[field] for field in fields}
                )
            if extra_ids and any(
                identity not in result["entries"] for identity in extra_ids
            ):
                committed_rev, documents, rows, *_ = committed_inputs(
                    settings.ledger, audit=True
                )
                scoped, start, end = timed_snapshot(
                    settings.ledger,
                    at,
                    base=settings.base_path,
                    pending=drafts.pending_purchase,
                    documents=documents,
                    lines=rows,
                    extra_ids=extra_ids,
                )
                base_rev = sha256(
                    repr((sqlite_key, committed_rev, start, end)).encode()
                ).hexdigest()[:16]
                return conditional_json(
                    request, {**scoped, "snapshot_revision": base_rev}
                )
            raw, encoded, tag = details()
            headers = {}
            if encoded:
                headers["Vary"] = "Accept-Encoding"
                encoding = negotiate_encoding(request.headers, ("zstd", "gzip"))
                if encoding:
                    raw = encoded[encoding]
                    headers["Content-Encoding"] = encoding
            return conditional_json(
                request,
                Response(raw, media_type="application/json", headers=headers or None),
                revision=tag,
            )

        root = settings.ledger
        if extra_ids:
            key, stamp, (result, start, end) = review_cache.snapshot(
                lambda inputs=None: timed_snapshot(
                    root,
                    at,
                    base=settings.base_path,
                    pending=drafts.pending_purchase,
                    **(inputs or dict(documents=load_readonly(root))),
                ),
                key=(
                    at.astimezone().date(),
                    settings.base_path,
                    drafts.review_generation,
                ),
                usable=usable,
            )
            if all(identity in result["entries"] for identity in extra_ids):
                base_rev = sha256(repr((key, stamp, start, end)).encode()).hexdigest()[
                    :16
                ]
                revision = sha256(
                    repr((key, stamp, start, end, None)).encode()
                ).hexdigest()
                return conditional_json(
                    request,
                    {**result, "snapshot_revision": base_rev},
                    revision=revision,
                )
            detail_key = (key, stamp, start, end, extra_ids)
            with review_details_lock:
                cached_detail = review_details_cache.get(detail_key)
                if cached_detail is not None:
                    review_details_cache.move_to_end(detail_key)
            if cached_detail is not None:
                scoped, detail_rev = cached_detail
                return conditional_json(request, scoped, revision=detail_rev)
            with ledger_read(root):
                stamp2 = review_cache.signature(root)
                documents, lines = load_readonly(root), records(root)
            scoped, start2, end2 = timed_snapshot(
                root,
                at,
                base=settings.base_path,
                pending=drafts.pending_purchase,
                documents=documents,
                lines=lines,
                extra_ids=extra_ids,
            )
            base_rev2 = sha256(repr((key, stamp2, start2, end2)).encode()).hexdigest()[
                :16
            ]
            scoped = {**scoped, "snapshot_revision": base_rev2}
            detail_rev = sha256(
                repr((key, stamp2, start2, end2, extra_ids)).encode()
            ).hexdigest()
            with review_details_lock:
                review_details_cache[(key, stamp2, start2, end2, extra_ids)] = (
                    scoped,
                    detail_rev,
                )
                review_details_cache.move_to_end((key, stamp2, start2, end2, extra_ids))
                while len(review_details_cache) > 32:
                    review_details_cache.popitem(last=False)
            return conditional_json(request, scoped, revision=detail_rev)
        with capture_snapshot(
            request, allow_stale=not request.query_params.get("fresh")
        ) as (lease, previous):
            if previous is not None:
                return snapshot_response(request, previous[1], stale=True)

            def pin():
                assert lease is not None
                stamp = review_cache.signature(root)
                inputs = dict(documents=load_readonly(root), lines=records(root))
                lease.close()
                return stamp, inputs

            key, stamp, (result, start, end) = review_cache.snapshot(
                lambda inputs=None: timed_snapshot(
                    root,
                    at,
                    base=settings.base_path,
                    pending=drafts.pending_purchase,
                    **(inputs or dict(documents=load_readonly(root))),
                ),
                key=(
                    at.astimezone().date(),
                    settings.base_path,
                    drafts.review_generation,
                ),
                usable=usable,
                locked=lease is not None,
                pin=pin if lease is not None else None,
            )
        # The validity window changes when a doubt becomes due or ages out, even
        # when the files stay unchanged. No per-request/build time enters the tag.
        revision = sha256(repr((key, stamp, start, end, fields)).encode()).hexdigest()
        if fields is None:
            base_rev = sha256(repr((key, stamp, start, end)).encode()).hexdigest()[:16]
            value = {**result, "snapshot_revision": base_rev}
        else:
            value = {field: result[field] for field in fields}
        return snapshot_reply(request, value, revision=revision)

    @app.get("/api/review")
    def review_queue(request: Request, summary: bool = False):
        fields = ("count", "important") if summary else ("count", "important", "items")
        return review_snapshot(request, fields)

    @app.get("/api/review/details")
    def review_details(request: Request, ids: str | None = None):
        from review import parse_extra_ids

        return review_snapshot(request, extra_ids=parse_extra_ids(ids))

    @app.get("/api/review/weekly")
    def weekly_status(
        request: Request,
        offset: int = Query(0, ge=0),
        limit: int = Query(20, ge=1, le=100),
    ):
        try:
            return conditional_json(request, worker.weekly.status(offset, limit))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/review/issues/{issue_id}/suggestion/{suggestion_id}")
    def review_suggestion(issue_id: str, suggestion_id: str):
        from review_decisions import open_suggestion

        link = dict(review_issue_id=issue_id, review_suggestion_id=suggestion_id)
        try:
            if active_sqlite:
                with read_settings(settings) as reader:
                    return open_suggestion(
                        reader, link, export=True, choice_root=settings.ledger
                    )
            with ledger_lock(settings.ledger):
                return open_suggestion(settings, link)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/review/sources/{identity}")
    def review_source(identity: str):
        from review_decisions import published

        if active_sqlite:
            rows = committed_audit()
        else:
            key = main_commit(settings.ledger)
            rows = published(settings.ledger, key)
        if row := next((r for r in rows if r["id"] == identity), None):
            return row
        raise HTTPException(404, "Unknown review source")

    @app.post("/api/review/issues/{issue_id}/keep/{operation_id}")
    def keep_review_issue(issue_id: str, operation_id: str, body: dict):
        from review_decisions import keep

        note = body.get("note", "")
        if set(body) - {
            "note",
            "covered_by",
            "corrected_by",
            "confirm",
        } or not isinstance(note, str):
            raise HTTPException(422, "Supply an optional note")
        try:
            return worker.call(
                lambda: keep(
                    settings,
                    issue_id,
                    operation_id,
                    note,
                    covered_by=body.get("covered_by"),
                    corrected_by=body.get("corrected_by"),
                    confirm=body.get("confirm"),
                ),
                kind="review-keep",
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/review/unattributed/{commit}")
    def attribute_review_commit(commit: str, body: dict):
        from review_decisions import attribute

        if set(body) != {"actor"} or body["actor"] not in ("user", "agent"):
            raise HTTPException(422, "Choose You or An agent")
        try:
            return worker.call(
                lambda: attribute(settings, commit, body["actor"]),
                kind="review-attribute",
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/review/issues/{issue_id}/{action}/{operation_id}")
    def review_message(
        issue_id: str,
        action: Literal["answer", "explain", "retry", "wait", "resume", "refresh"],
        operation_id: str,
        body: dict,
    ):
        from review_followup import owner_message, retry, set_evidence_wait
        from review_decisions import REFRESH_EDIT

        text, draft_id = body.get("text", ""), body.get("draft_id")
        if (
            set(body) - {"text", "draft_id"}
            or not isinstance(text, str)
            or draft_id is not None
            and (action != "answer" or not isinstance(draft_id, str))
            or action in ("retry", "wait", "resume", "refresh")
            and body
        ):
            raise HTTPException(
                422, "Supply optional text and an attachment draft for Answer"
            )

        def apply():
            if action in ("wait", "resume"):
                return set_evidence_wait(worker.weekly, issue_id, operation_id, action)
            result = (
                retry(worker.weekly, issue_id, operation_id)
                if action == "retry"
                else owner_message(
                    settings,
                    drafts,
                    issue_id,
                    operation_id,
                    action,
                    REFRESH_EDIT if action == "refresh" else text,
                    draft_id,
                )
            )
            worker.weekly.reschedule()
            return result

        try:
            return worker.call(apply, kind="review-message")
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/entries/{entry_id}/review-history")
    def entry_review_history(
        entry_id: str, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=50)
    ):
        from review_decisions import entry_issues, issue_history, latest_published

        _, rows = latest_published(settings.ledger)
        return issue_history(
            rows,
            entry_issues(rows).get(entry_id, set()),
            offset,
            limit,
            base=settings.base_path,
        )

    @app.post("/api/review/weekly")
    def weekly_action(body: WeeklyAction):
        try:
            return worker.call(
                lambda: worker.weekly.action(body.action, body.request_id, body.run_id),
                kind="weekly-review",
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/review/import-preview")
    def review_import_preview(body: dict):
        from review import import_preview
        from ledger_lock import ledger_lock

        try:
            if active_sqlite:
                with read_settings(settings) as reader:
                    return import_preview(reader.ledger, body, clock=review_clock)
            with ledger_lock(settings.ledger):
                return import_preview(settings.ledger, body, clock=review_clock)
        except (ValueError, TypeError, ArithmeticError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/review/actions")
    def review_action(body: dict):
        from review import apply

        try:
            return worker.call(
                lambda: apply(settings, body, clock=review_clock),
                kind="review-" + str(body.get("action")),
            )
        except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/drafts", status_code=201)
    def create(body: Edit | None = None):
        body = body or Edit()
        try:
            draft = drafts.create(
                body.text, body.pieces, body.client_time, body.client_zone
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        draft["client_updated_at"] = body.client_updated_at
        draft["declined_rules"] = body.declined_rules
        drafts.put(draft)
        return public(draft)

    @app.get("/api/drafts")
    def list_drafts(
        request: Request,
        include_added: bool = False,
        include_review: bool = False,
        review_issue_id: str | None = None,
        review_offset: int = Query(0, ge=0),
        review_limit: int = Query(20, ge=1, le=50),
    ):
        drafts.purge()
        committed = rows = weekly_state = receipts = None
        stale = False
        if active_sqlite and include_review:
            from review_decisions import queue_projection

            def build(revision, documents, rows, unrecorded, _):
                history = [
                    dict(commit=commit, message=message)
                    for commit, _, message in unrecorded
                ]
                return (
                    revision,
                    queue_projection(
                        settings, revision, settings.ledger, documents, rows, history
                    ),
                    rows,
                )

            (draft_rows, weekly_state), (_, committed, rows) = live_then_committed(
                settings.ledger,
                lambda: (drafts.all(), worker.weekly.state()),
                lambda: queue_review_cache.committed(build, audit=True, cutover=True),
            )
        elif include_review:
            from review_decisions import published, queue as review_queue_snapshot

            root = settings.ledger
            revision = main_commit(root)
            committed = review_queue_snapshot(settings, revision)
            rows = published(root, revision)
            draft_rows, weekly_state = drafts.all(), worker.weekly.state()
            with capture_snapshot(request) as (lease, previous):
                ticket = getattr(request.state, "capture", None)
                receipts = (
                    receipt_rows(draft_rows, locked=lease is not None)
                    if previous is None
                    else previous
                )
            stale = previous is not None or revision != main_commit(root)
            if ticket is not None and not stale:
                remember_snapshot(request, ticket, receipts)
        else:
            draft_rows = drafts.all()
        visible = (
            d
            for d in draft_rows
            if include_added
            or d["state"] != "added"
            or d.get("receipt_reading", {}).get("state")
            in ("queued", "reading", "ready", "question", "failed")
        )
        listed = sorted(
            public_many(visible, rows if active_sqlite else receipts),
            key=lambda d: d["created_at"],
        )
        if include_review:
            from review_followup import queue

            review = queue(
                worker.weekly,
                committed,
                review_issue_id,
                review_offset,
                review_limit,
                rows=rows,
                state=weekly_state,
            )
            result = dict(drafts=listed, review=review)
            if stale:
                result["fresh"] = False
            return conditional_json(request, result)
        return conditional_json(request, listed)

    @app.get("/api/drafts/{identity}")
    def read(identity: str):
        try:
            value = drafts.get(identity, include_discarded=True)
            return public_many([value])[0]
        except FileNotFoundError:
            raise HTTPException(404, "Unknown item")

    @app.get("/api/drafts/{identity}/events")
    def draft_events(
        identity: str, response: Response, after: int = Query(0, ge=0, le=2**63 - 1)
    ):
        get(identity, release_expired_claim=False)
        response.headers["Cache-Control"] = "no-store"
        return read_events(drafts.folder(identity), after)

    @app.patch("/api/drafts/{identity}")
    def update(identity: str, body: Edit):
        with drafts.mutex:
            draft = get(identity)
            require(draft, "editing")
            values = body.model_dump(exclude_unset=True)
            if "client_time" in values or "client_zone" in values:
                try:
                    values.update(client_context(body.client_time, body.client_zone))
                except ValueError as exc:
                    raise HTTPException(422, str(exc))
            if "declined_rules" in values:
                values["declined_rules"] = sorted(
                    set(draft.get("declined_rules", [])) | set(values["declined_rules"])
                )
            if "file_choices" in values:
                values["file_choices"] = {
                    f["id"]: body.file_choices[f["id"]].model_dump(exclude_none=True)
                    for f in draft["files"]
                    if f["id"] in body.file_choices
                }
            draft.update(values, updated_at=drafts.clock().isoformat())
            drafts.put(draft)
            return public(draft)

    @app.post("/api/drafts/{identity}/files", status_code=201)
    def upload(
        identity: str,
        files: list[UploadFile] = File(...),
        upload_id: str | None = Form(None),
        claim_token: str | None = Form(None),
    ):
        with drafts.mutex:
            draft = get(identity)
            if claim_token:
                try:
                    drafts.require_claim(draft, claim_token)
                except ValueError as exc:
                    raise HTTPException(409, str(exc))
                draft.pop("account_consent", None)
                draft.pop("hand_checks", None)
            else:
                require(draft, "editing")
            if upload_id is not None:
                if not re.fullmatch("[a-f0-9]{32}", upload_id) or len(files) != 1:
                    raise HTTPException(422, "An upload id identifies one file")
                if upload_id in draft.get("cancelled_uploads", []):
                    return public(draft)
                if any(f["id"] == upload_id for f in draft["files"]):
                    return public(draft)
            if len(files) > MAX_FILES_PER_REQUEST:
                raise HTTPException(
                    413, f"At most {MAX_FILES_PER_REQUEST} files per upload request"
                )
            if len(files) + len(draft["files"]) > MAX_FILES:
                raise HTTPException(413, f"At most {MAX_FILES} files per item")
            staged = []
            for file in files:
                data = file.file.read(UPLOAD_FILE_BYTES + 1)
                if len(data) > UPLOAD_FILE_BYTES:
                    raise HTTPException(413, "At most 25 MB per file")
                extension, media = sniff(data, None if claim_token else file.filename)
                info = dict(
                    id=upload_id or secrets.token_hex(16),
                    original_name=file.filename or "Attachment",
                    extension=extension,
                    media_type=media,
                    size=len(data),
                )
                info["name"] = info["id"] + extension
                staged.append((info, data))
            folder = drafts.folder(identity) / "files"
            try:
                for info, data in staged:
                    (folder / info["name"]).write_bytes(data)
                draft["files"].extend(info for info, _ in staged)
                drafts.put(draft)
            except BaseException:
                for info, _ in staged:
                    (folder / info["name"]).unlink(missing_ok=True)
                raise
            return public(draft)

    @app.get("/api/drafts/{identity}/files/{file_id}")
    def read_file(identity: str, file_id: str, request: Request, thumb: bool = False):
        draft = get(identity)
        if draft["state"] == "added" and not draft.get("statement_file"):
            raise HTTPException(404, "Unknown file")
        file = next((f for f in draft["files"] if f["id"] == file_id), None)
        path = drafts.folder(identity) / "files" / file["name"] if file else None
        if not file or not path or not path.is_file() or path.is_symlink():
            raise HTTPException(404, "Unknown file")
        if thumb:
            thumb_resp = thumbnail_response(
                request,
                path,
                file["media_type"],
                cache_control="private, max-age=3600",
            )
            if thumb_resp is not None:
                return thumb_resp
        return FileResponse(
            path, media_type=file["media_type"], headers={"Cache-Control": "no-store"}
        )

    @app.delete("/api/drafts/{identity}/files/{file_id}")
    def remove_file(identity: str, file_id: str, claim_token: str | None = None):
        with drafts.mutex:
            draft = get(identity)
            if claim_token:
                try:
                    drafts.require_claim(draft, claim_token)
                except ValueError as exc:
                    raise HTTPException(409, str(exc))
                draft.pop("account_consent", None)
                draft.pop("hand_checks", None)
            else:
                require(draft, "editing")
            file = next((f for f in draft["files"] if f["id"] == file_id), None)
            if not file:
                raise HTTPException(404, "Unknown file")
            draft["files"].remove(file)
            draft.get("file_choices", {}).pop(file_id, None)
            (drafts.unlocked_folder(draft) / file["name"]).unlink(missing_ok=True)
            drafts.put(draft)
            # A fix's opening attachments survive Cancel even when removed in the form.
            if not any(
                f["name"] == file["name"]
                for f in (
                    draft.get("agent_proposal") or draft.get("cancel_snapshot") or {}
                ).get("files", [])
            ):
                (drafts.folder(identity) / "files" / file["name"]).unlink(
                    missing_ok=True
                )
            return public(draft)

    @app.delete("/api/drafts/{identity}/uploads/{upload_id}")
    def cancel_upload(identity: str, upload_id: str):
        if not re.fullmatch("[a-f0-9]{32}", upload_id):
            raise HTTPException(422, "Invalid upload id")
        with drafts.mutex:
            draft = get(identity)
            require(draft, "editing")
            cancelled = draft.setdefault("cancelled_uploads", [])
            if upload_id not in cancelled:
                cancelled.append(upload_id)
            removed = [f for f in draft["files"] if f["id"] == upload_id]
            draft["files"] = [f for f in draft["files"] if f["id"] != upload_id]
            draft.get("file_choices", {}).pop(upload_id, None)
            drafts.put(draft)
            for file in removed:
                (drafts.unlocked_folder(draft) / file["name"]).unlink(missing_ok=True)
                (drafts.folder(identity) / "files" / file["name"]).unlink(
                    missing_ok=True
                )
            return public(draft)

    @app.patch("/api/drafts/{identity}/unsent-answer")
    def keep_answer(identity: str, body: UnsentAnswer):
        with drafts.mutex:
            draft = get(identity)
            require(draft, "question")
            if (
                body.question_index != len(draft["questions"]) - 1
                or draft["questions"][-1]["answer"] is not None
            ):
                raise HTTPException(409, "This question has already changed")
            draft["unsent_answer"] = body.model_dump()
            drafts.put(draft)
            return public(draft)

    def atomic_words_documents(root):
        return read_json(root / "data/accounts.json")["accounts"], read_manifest(root)

    @app.post("/api/add/interpret")
    def interpret_words(body: dict):
        from add_intake import word_statement

        # These independently replaced documents are enough for a hint.
        # Saves validate the linked store under the ledger lock.
        try:
            if active_sqlite:
                (_, accounts, manifest), _, _ = typing_projection()
            else:
                accounts, manifest = atomic_words_documents(settings.ledger)
        except (OSError, ValueError, KeyError, TypeError):
            # Rollback may briefly restore an empty document. A typing hint can
            # be blank; the locked save still validates the complete store.
            return dict(kind="expense", account=None)
        return word_statement(
            str(body.get("text", ""))[:100000], accounts, manifest.get("locale", "en")
        )

    async def intake_body(request):
        # Avoid validation errors echoing passwords into responses or diagnostics.
        body = await request.json()
        if (
            not isinstance(body, dict)
            or not isinstance(body.get("choices", {}), dict)
            or not isinstance(body.get("passwords", {}), dict)
        ):
            raise HTTPException(422, "Invalid file choices")
        return body

    @app.post("/api/drafts/{identity}/interpret")
    async def interpret_add(identity: str, request: Request):
        from add_intake import interpret

        body = await intake_body(request)

        def preview():
            try:
                if active_sqlite:
                    (_, accounts, manifest), _, authority = typing_projection()
                    if authority.get("fresh") is False:
                        with committed_reader() as reader:
                            accounts, manifest = atomic_words_documents(reader.ledger)
                else:
                    accounts, manifest = atomic_words_documents(settings.ledger)
                with drafts.mutex:
                    draft = get(identity)
                    require(draft, "editing")
                    return interpret(
                        settings,
                        drafts,
                        {
                            **draft,
                            "text": str(body.get("text", draft["text"]))[:100000],
                        },
                        body.get("choices"),
                        body.get("passwords"),
                        words_context=(accounts, manifest.get("locale", "en")),
                    )
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

        return await run_in_threadpool(preview)

    @app.post("/api/drafts/{identity}/continue")
    async def continue_add(identity: str, request: Request):
        from add_intake import interpret, unlock_receipts
        from currency_settings import create_account

        body = await intake_body(request)

        def dispatch(direct=False):
            with drafts.mutex:
                draft = get(identity)
                if draft.get("intake_result"):
                    return draft["intake_result"]
                if (
                    active_sqlite
                    and "intake_receipts" in draft
                    and draft["state"] != "editing"
                ):
                    return dict(blocked=False, statements=[], drafts=[public(draft)])
                require(draft, "editing")
                previews = interpret(
                    settings, drafts, draft, body.get("choices"), body.get("passwords")
                )
                blocked = [
                    f
                    for f in previews["files"]
                    if f["kind"] == "ambiguous" or f.get("mismatch") or f.get("locked")
                ]
                if blocked:
                    return dict(
                        blocked=True, interpretation=previews, statements=[], drafts=[]
                    )
                if direct and any(
                    f["kind"] == "statement" and f.get("new_account")
                    for f in previews["files"]
                ):
                    return None  # Creating an account commits: it takes a FIFO turn.
                original = deepcopy(
                    {
                        key: draft.get(key)
                        for key in (
                            "text",
                            "pieces",
                            "files",
                            "client_time",
                            "client_zone",
                        )
                    }
                )

            def current():
                latest = get(identity)
                if latest.get("intake_result"):
                    return latest
                require(latest, "editing")
                if latest.get("discard_requested") or any(
                    latest.get(key) != value for key, value in original.items()
                ):
                    raise ValueError(
                        "This draft changed while preparing its accounts. Review it and Continue again."
                    )
                return latest

            # Account creation commits under the ledger lock: never retain the
            # draft mutex across it. Successful stages survive a changed draft,
            # so an HTTP retry reuses the account instead of creating it again.
            for preview in previews["files"]:
                if preview["kind"] != "statement" or not preview.get("new_account"):
                    continue
                file_id, spec = preview["id"], preview["new_account"]
                with drafts.mutex:
                    latest = current()
                    if latest.get("intake_result"):
                        return latest["intake_result"]
                    if file_id in latest.get("intake_accounts", {}):
                        staged_spec = latest.get("intake_account_specs", {}).get(
                            file_id
                        )
                        if staged_spec is not None and staged_spec != spec:
                            raise ValueError(
                                "An account was already created for this file. Choose that account before continuing."
                            )
                        continue
                    if active_sqlite:
                        # Recovery finds this account by its receipt after a stop.
                        latest.setdefault("intake_account_pending", {})[file_id] = spec
                        drafts.put(latest)
                intake = {"intake": (identity, file_id)} if active_sqlite else {}
                account = create_account(
                    settings, spec["kind"], spec["name"], spec["currency"], **intake
                )["account"]
                with drafts.mutex:
                    # Keep the latest autosave/Trash metadata, even when this
                    # request must now refuse to dispatch its old interpretation.
                    latest = drafts.get(identity, include_discarded=True)
                    latest.setdefault("intake_accounts", {}).setdefault(
                        file_id, account
                    )
                    latest.setdefault("intake_account_specs", {}).setdefault(
                        file_id, deepcopy(spec)
                    )
                    latest.get("intake_account_pending", {}).pop(file_id, None)
                    drafts.put(latest)
                    current()
            with drafts.mutex:
                draft = current()
                if draft.get("intake_result"):
                    return draft["intake_result"]
                statements_out = []
                for preview in previews["files"]:
                    if preview["kind"] != "statement":
                        continue
                    file = next(f for f in draft["files"] if f["id"] == preview["id"])
                    account = preview.get("account")
                    if preview.get("new_account"):
                        account = draft["intake_accounts"][file["id"]]
                    with statements.mutex:
                        existing = next(
                            (
                                s
                                for s in statements.all()
                                if s.get("intake_file") == file["id"]
                                and s.get("intake_draft") == identity
                            ),
                            None,
                        )
                        if existing:
                            session = existing
                        else:
                            session = statements.create(
                                (
                                    drafts.folder(identity) / "files" / file["name"]
                                ).read_bytes(),
                                file["original_name"],
                                client_time=draft["client_time"],
                                client_zone=draft["client_zone"],
                            )
                            session.update(
                                intake_draft=identity,
                                intake_file=file["id"],
                                assigned_account=account,
                                agent_requested=not bool(preview.get("reader")),
                                recognised_reader=preview.get("reader"),
                            )
                            if preview.get("reader"):
                                metadata = statements.documents("data/accounts.json")[
                                    settings.ledger / "data/accounts.json"
                                ]["accounts"]
                                source = preview.get("source_account") or preview.get(
                                    "account"
                                )
                                config = metadata.get(source, {}).get("statement")
                                if config:
                                    session["reader_config"] = config
                            statements.put(session)
                            if session["state"] == "locked":
                                session = statements.unlock(
                                    session["id"],
                                    body.get("passwords", {}).get(file["id"], ""),
                                )
                        statements_out.append(session)
                statement_ids = {
                    f["id"] for f in previews["files"] if f["kind"] == "statement"
                }
                draft["files"] = [
                    f for f in draft["files"] if f["id"] not in statement_ids
                ]
                expense = bool(draft["files"]) or previews["expense_words"]
                draft_out = []
                if expense:
                    draft["intake_receipts"] = {
                        f["id"]: f.get("password_required", False)
                        for f in previews["files"]
                        if f["kind"] == "receipt"
                    }
                    # The agent reads a private copy; filing uses the original.
                    with unlock_receipts(drafts, draft, body.get("passwords", {})):
                        drafts.save_time(
                            draft, body.get("client_time"), body.get("client_zone")
                        )
                        draft_out = [queue(draft)]
                else:
                    draft["intake_complete"] = True
                    drafts.put(draft)
                result = dict(
                    blocked=False, statements=statements_out, drafts=draft_out
                )
                draft["intake_result"] = result
                drafts.put(draft)
                worker.wake.set()
                return result

        try:
            # Queueing a draft and opening statement sessions commit nothing, so Continue
            # answers at once (queued now) while another draft's agent runs.
            result = await run_in_threadpool(
                worker.here, lambda: dispatch(True), "intake"
            )
            if result is None:
                result = await run_in_threadpool(
                    worker.call, dispatch, "intake", announce=True
                )
            return result
        except (ValueError, LedgerLockTimeout, HTTPException) as exc:
            with drafts.mutex:
                try:
                    accounts = drafts.get(identity, include_discarded=True).get(
                        "intake_accounts", {}
                    )
                except FileNotFoundError:
                    accounts = {}
            if accounts:
                saved = ", ".join(sorted(set(accounts.values())))
                reason = (
                    "The ledger is busy."
                    if isinstance(exc, LedgerLockTimeout)
                    else (getattr(exc, "detail", None) or str(exc))
                )
                raise HTTPException(
                    409,
                    f"{reason} Accounts already saved: {saved}. Continue resumes the remaining files.",
                ) from None
            if isinstance(exc, ValueError):
                raise HTTPException(409, str(exc)) from None
            raise

    @app.post("/api/drafts/{identity}/save")
    def save(identity: str, body: SaveTime | None = None):
        with drafts.mutex:
            draft = get(identity)
            if active_sqlite and draft["state"] in ("queued", "working", "added"):
                return public(draft)
            require(draft, "editing")
            if any(
                f.get("extension") in (".csv", ".xlsx", ".xls") for f in draft["files"]
            ):
                raise HTTPException(409, "Use Continue to read statement files")
            body = body or SaveTime()
            try:
                drafts.save_time(draft, body.client_time, body.client_zone)
            except ValueError as exc:
                raise HTTPException(422, str(exc))
            return queue(draft)

    @app.post("/api/drafts/{identity}/answer")
    def answer(identity: str, body: Answer):
        if body.prepared_choice is None and not body.answer.strip():
            raise HTTPException(422, "Answer must not be blank")
        with drafts.mutex:
            draft = get(identity)
            rule_question = draft.get("rule_question")
            if body.prepared_choice is not None:
                from proposal_consent import proposal_hash

                if body.answer or body.rule_choice is not None:
                    raise HTTPException(422, "Choose one action.")
                if draft.get("selected_choice") == body.prepared_choice:
                    return public(draft)
                require(draft, "question")
                choice = next(
                    (
                        c
                        for c in draft.get("prepared_choices", [])
                        if c["key"] == body.prepared_choice
                    ),
                    None,
                )
                if not choice or rule_question or draft.get("hand_form"):
                    raise HTTPException(
                        409, "The options changed. Check this item again."
                    )
                proposal = choice["proposal"]
                try:
                    files = drafts.payment_files(draft)
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from exc
                if (
                    proposal_hash([identity, draft["questions"], files, proposal])
                    != body.prepared_choice
                ):
                    raise HTTPException(
                        409, "The evidence or question changed. Check this item again."
                    )
                entry = proposal["entry"]
                expense, payer = entry["postings"]
                selected = f"{entry['date']} · {expense['amount']} {expense['commodity']} · {expense['account']} · {payer['account']}"
                draft["questions"][-1].update(answer=selected, answered_at=now())
                draft.pop("unsent_answer", None)
                draft.update(
                    selected_choice=body.prepared_choice, payment_attachments=files
                )
                return queue(draft, proposal)
            if body.rule_choice is not None:
                from rules_service import RULE_CHOICES

                if not rule_question or rule_question["id"] != body.rule_choice:
                    raise HTTPException(
                        409, "The rule question changed. Review the current item."
                    )
                question = draft["questions"][rule_question["index"]]
                if question["answer"] == body.answer:
                    return public(draft)
                require(draft, "question")
                if (
                    question["answer"] is not None
                    or rule_question["index"] != len(draft["questions"]) - 1
                ):
                    raise HTTPException(
                        409, "The rule question has already been answered."
                    )
                if body.answer not in RULE_CHOICES:
                    raise HTTPException(
                        422, "Choose This payment only or Update the rule too."
                    )
                question.update(answer=body.answer, answered_at=now())
                draft.pop("unsent_answer", None)
                return queue(draft, draft["proposal"])
            require(draft, "question")
            if rule_question and rule_question["index"] == len(draft["questions"]) - 1:
                raise HTTPException(409, "Choose an answer on the rule question.")
            draft.pop("account_question", None)
            draft.pop("account_proposal", None)
            draft.pop("account_consent", None)
            draft.pop("currency_request", None)
            draft.pop("currency_proposal", None)
            draft["questions"][-1].update(answer=body.answer, answered_at=now())
            draft.pop("unsent_answer", None)
            return queue(draft)

    @app.post("/api/drafts/{identity}/currency")
    def currency_answer(identity: str, body: CurrencyAnswer):
        from currency_drafts import resolve

        with drafts.mutex:
            draft = get(identity)
            require(draft, "question")
            try:
                resolve(draft, settings.ledger, **body.model_dump())
                draft["questions"][-1]["answered_at"] = now()
            except (ValueError, ArithmeticError, KeyError) as exc:
                raise HTTPException(422, str(exc)) from exc
            return queue(draft, draft["proposal"])

    @app.post("/api/drafts/{identity}/approve-accounts")
    def approve_accounts(identity: str, body: dict):
        from proposal_consent import proposal_hash

        with drafts.mutex:
            draft = get(identity)
            require(draft, "question")
            proposal = draft.get("account_proposal")
            if not proposal or body.get("proposal_hash") != proposal_hash(proposal):
                raise HTTPException(409, "The proposal changed; review it again")
            from transactions import Transaction

            try:
                prepared = Transaction(settings, drafts, draft).prepare(proposal)
            except (ValueError, TypeError, ArithmeticError) as exc:
                raise HTTPException(409, error_detail(exc))
            draft["account_consent"] = dict(
                proposal_hash=prepared["proposal_hash"],
                accounts=prepared["accounts_requiring_consent"],
                method="create-and-add",
            )
            draft.pop("account_question", None)
            draft["questions"][-1].update(answer="Create and add", answered_at=now())
            return queue(draft, proposal)

    @app.post("/api/drafts/{identity}/claim")
    def claim_draft(identity: str, body: dict):
        from hand_finish import prefill, edit_baseline

        with drafts.mutex:
            draft = get(identity)
            if draft.get("bill_request"):
                raise HTTPException(
                    409,
                    "This item is saving a bill; retry the bill or discard the item",
                )
            if draft.get("correction_save") or (
                active_sqlite and draft.get("discard_requested")
            ):
                raise HTTPException(
                    409,
                    "Save is in progress; check its result before editing or discarding this item",
                )
            try:
                token = drafts.claim(
                    draft, body.get("claim_token"), body.get("previous_token")
                )
            except ValueError as exc:
                raise HTTPException(409, str(exc))
            draft.setdefault(
                "hand_reason",
                (worker.pause.status() or {}).get("reason")
                or (draft.get("runs") or [{}])[-1].get("failure_kind")
                or {
                    "queued": "waiting for the agent",
                    "question": "agent question",
                    "failed": "agent could not finish",
                }[draft["state"]],
            )
            baseline = (
                edit_baseline(settings, draft) if draft.get("correction") else None
            )
            drafts.put(draft)
            return dict(
                draft=public(draft),
                claim_token=token,
                form=prefill(settings, draft),
                original_form=baseline["form"] if baseline else None,
                baseline=baseline,
            )

    @app.post("/api/drafts/{identity}/hand-form")
    def save_hand_form(identity: str, body: dict):
        from hand_finish import preview

        with drafts.mutex:
            draft = get(identity)
            try:
                drafts.require_claim(draft, body.get("claim_token", ""))
            except ValueError as exc:
                raise HTTPException(409, str(exc))
            if not isinstance(body.get("proposal"), dict):
                raise HTTPException(422, "A proposal is required")
            if draft.get("correction"):
                if "sources" in body:
                    draft["correction"]["sources"] = body["sources"]
                if "reason" in body:
                    if (
                        not isinstance(body["reason"], str)
                        or len(body["reason"]) > 10000
                    ):
                        raise HTTPException(422, "Enter a short correction reason")
                    draft["correction"]["reason"] = body["reason"]
            return preview(settings, drafts, draft, body["proposal"])

    @app.post("/api/drafts/{identity}/hand-add")
    def add_hand_form(identity: str, body: dict):
        if get(identity).get("correction"):
            raise HTTPException(
                409, "Use Save correction to keep the saved entry identity"
            )
        from hand_finish import preview
        from proposal_consent import proposal_hash

        with drafts.mutex:
            draft = get(identity)
            try:
                drafts.require_claim(draft, body.get("claim_token", ""))
            except ValueError as exc:
                raise HTTPException(409, error_detail(exc))
            proposal = draft.get("hand_form")
            if not proposal or body.get("proposal_hash") != proposal_hash(proposal):
                raise HTTPException(409, "The form changed; check it again")
            checked = preview(settings, drafts, draft, proposal, submit=True)
            if not checked["ok"]:
                raise HTTPException(422, checked.get("refusal") or checked["checks"][0])
            accounts = body.get("approved_accounts", [])
            if not isinstance(accounts, list) or set(accounts) != set(
                checked["new_accounts"]
            ):
                raise HTTPException(409, "Tick every new account before adding")
            drafts.release_claim(draft)
            draft.pop("usual_payment", None)
            draft.pop("usual_rule_hash", None)
            draft["finished_by"] = dict(
                actor="user", reason=draft["hand_reason"].replace("_", " ")
            )
            draft["account_consent"] = dict(
                proposal_hash=checked["proposal_hash"],
                accounts=accounts,
                method="hand-ticks",
            )
            draft.pop("account_question", None)
            draft.pop("currency_request", None)
            draft.pop("refusal", None)
            # Retain the original FIFO position. Human proposals bypass agent pauses.
            draft.update(
                state="queued",
                save_attempt=now(),
                queued_at=draft.get("queued_at") or now(),
                proposal=proposal,
                error=None,
                waiting=None,
            )
            drafts.put(draft)
            drafts.save_requests[identity] = save_timing.queued()
            worker.wake.set()
            return public(draft)

    @app.get("/api/drafts/{identity}/edit-status")
    def edit_status(identity: str):
        from replacements import entry_hash

        info = get(identity).get("correction")
        if not info:
            raise HTTPException(409, "This item is not an entry edit")
        entry_id = info["entry_id"]

        def current_entry():
            documents = (
                committed_inputs(settings.ledger)[1]
                if active_sqlite
                else load_readonly(settings.ledger)
            )
            return next((e for e in entries(documents) if e["id"] == entry_id), None)

        current = (
            current_entry()
            if active_sqlite
            else edit_status_cache.get(current_entry, key=entry_id)
        )
        return dict(
            changed=not current or entry_hash(current) != info["version"],
            entry_id=entry_id,
            date=current["date"] if current else None,
        )

    @app.post("/api/drafts/{identity}/cancel-edit")
    def cancel_edit(identity: str, body: dict):
        # Temporary editing state has no bookkeeping outcome: no transaction,
        # audit or Trash. The claim serializes this with pending form writes.
        from ledger_lock import ledger_lock

        with ledger_lock(settings.ledger), drafts.mutex:
            try:
                draft = drafts.get(identity)
            except FileNotFoundError:
                return dict(cancelled=True)  # lost Cancel acknowledgement
            if draft.get("correction_save"):
                raise HTTPException(
                    409, "Save has started; check its result before cancelling"
                )
            if not draft.get("correction") or draft["state"] == "added":
                raise HTTPException(409, "This item is not an unsaved entry edit")
            try:
                if draft.get("claim"):
                    if draft["claim"]["token"] != body.get("claim_token"):
                        raise ValueError(
                            "Another editor is editing this item. Reopen it after that editor finishes."
                        )
                    drafts.require_claim(draft, body.get("claim_token", ""))
                else:
                    # Expiry releases ownership, not the obligation to discard.
                    drafts.claim(draft, body.get("claim_token"))
            except ValueError as exc:
                raise HTTPException(409, str(exc))
            if draft.get("ledger_fix"):
                from hand_finish import restore_baseline

                restore_baseline(settings, drafts, draft)
                drafts.release_claim(draft)
                drafts.put(draft)
            else:
                shutil.rmtree(drafts.folder(identity))
                drafts.changed.notify_all()
            return dict(cancelled=True)

    @app.post("/api/drafts/{identity}/release")
    def release_draft(identity: str, body: dict):
        with drafts.mutex:
            try:
                draft = drafts.get(identity, include_discarded=True)
            except FileNotFoundError:
                return dict(released=True)
            if draft.get("trashed_at") or not draft.get("claim"):
                return public(draft)
            try:
                drafts.require_claim(draft, body.get("claim_token", ""))
            except ValueError as exc:
                raise HTTPException(409, str(exc))
            if isinstance(body.get("proposal"), dict):
                draft["hand_form"] = body["proposal"]
            drafts.release_claim(draft)
            drafts.put(draft)
            worker.wake.set()
            return public(draft)

    @app.post("/api/drafts/{identity}/resolve-refusal")
    def resolve_refusal(identity: str, body: dict):
        with drafts.mutex:
            draft = get(identity)
            require(draft, "failed")
            if not draft.get("refusal"):
                raise HTTPException(409, "This draft has no confirmed-balance refusal")
            if body.get("action") == "answer":
                for key in (
                    "usual_payment",
                    "usual_rule_hash",
                    "finished_by",
                    "account_consent",
                ):
                    draft.pop(key, None)
                draft["proposal"] = None
                draft["questions"].append(
                    dict(
                        question="Which account or date should be used instead?",
                        answer=None,
                        asked_at=now(),
                    )
                )
                draft["state"] = "question"
            elif body.get("action") == "edit":
                draft.update(state="editing", proposal=None, hand_form=None, error=None)
                for key in (
                    "usual_payment",
                    "usual_rule_hash",
                    "usual_request",
                    "finished_by",
                    "account_consent",
                    "intake_result",
                ):
                    draft.pop(key, None)
                draft.pop("refusal", None)
            else:
                raise HTTPException(422, "Choose edit or answer")
            drafts.put(draft)
            return public(draft)

    @app.get("/api/drafts/{identity}/retry-check")
    def check_fix_retry(identity: str):
        from hand_finish import retry_check

        with drafts.mutex:
            draft = get(identity)
            require(draft, "failed")
            if not draft.get("ledger_fix") or not draft.get("correction"):
                raise HTTPException(409, "This item is not a fix proposal")
            result = retry_check(settings, draft)
            drafts.put(draft)
            return result

    @app.post("/api/drafts/{identity}/retry")
    def retry(identity: str, body: dict | None = None):
        with drafts.mutex:
            draft = get(identity)
            if draft.get("receipt_reading", {}).get("state") == "failed":
                if not supported("receipt-details", active_sqlite):
                    raise HTTPException(409, NEEDS_WRITER)
                draft["receipt_reading"].update(
                    state="queued",
                    queued_at=now(),
                    consecutive_timeouts=0,
                    message=None,
                    attempt_runs=[],
                )
                drafts.put(draft)
                worker.wake.set()
                return public(draft)
            if draft.get("ledger_fix", {}).get("state") == "resolved":
                raise HTTPException(
                    409, "The ledger check now passes. Discard this proposal instead."
                )
            require(draft, "failed")
            if draft.get("refusal"):
                raise HTTPException(
                    409,
                    "Change the account or date, or answer the agent before sending this item again",
                )
            if draft.get("ledger_fix") and draft.get("correction"):
                from hand_finish import retry_check, restore_baseline

                check = retry_check(settings, draft)
                if (
                    check["replace_edits"]
                    and (body or {}).get("replace_edits") != check["version"]
                ):
                    raise HTTPException(
                        409,
                        "Your kept changes would be replaced. Choose Retry again to review and confirm.",
                    )
                restore_baseline(settings, drafts, draft)
                draft["ledger_fix"].update(state="queued", message=None, question=None)
            from add_intake import unlock_receipts

            try:
                drafts.check_payment_files(draft)
                draft["check_errors"] = []
                if draft.get("finished_by"):
                    return queue(draft, draft.get("hand_form"))
                drafts.expire_unlocks(draft, drafts.clock())
                with unlock_receipts(drafts, draft, (body or {}).get("passwords", {})):
                    return queue(
                        draft,
                        draft.get("proposal")
                        if draft.get("usual_payment") or draft.get("rule_question")
                        else None,
                    )
            except (ValueError, OSError) as exc:
                detail = error_detail(exc)
                if not draft.get("finished_by") and (
                    locked := drafts.locked_receipts(draft)
                ):
                    detail = dict(
                        kind="receipt_passwords_needed",
                        message=str(exc),
                        file_ids=[f["id"] for f in locked],
                    )
                raise HTTPException(409, detail) from exc

    @app.post("/api/drafts/{identity}/receipt-dismiss")
    def dismiss_receipt(identity: str):
        with drafts.mutex:
            draft = get(identity)
            reading = draft.get("receipt_reading", {})
            if reading.get("state") == "dismissed":
                return public(draft)
            if reading.get("state") != "failed":
                raise HTTPException(
                    409, "This receipt reading is not waiting to be dismissed"
                )
            from outcomes import queue_outcome

            snapshot = {
                **draft,
                "runs": reading.get("attempt_runs", []),
                "result": {"sources": reading["sources"]},
                "error": None,
            }
            queue_outcome(snapshot, "discarded")
            draft["audit_pending"] = snapshot["audit_pending"]
            reading.update(
                state="dismissed",
                message="The payment and its filed receipt are kept as they are.",
            )
            drafts.put(draft)
        worker.wake.set()
        return public(draft)

    @app.get("/api/entries/{entry_id}/retention")
    def entry_retention(entry_id: str):
        try:
            if not active_sqlite:
                return retention.eligibility(entry_id)
            from format3_store import pinned_export
            from store import entries

            for attempt in range(2):
                revision, inputs = committed_retention()
                entry = next(
                    (e for e in entries(inputs["documents"]) if e["id"] == entry_id),
                    None,
                )
                if entry is None:
                    raise ValueError("Unknown entry")
                if not any(source.startswith("Bills/") for source in entry["evidence"]):
                    return retention.entry_status(entry=entry, **inputs)
                try:
                    with (
                        request_deadline.set(time.monotonic() + REQUEST_LOCK_WAIT),
                        pinned_export(settings.ledger, revision) as generation,
                    ):
                        return retention.entry_status(
                            entry=entry, evidence_root=generation, **inputs
                        )
                except ValueError as exc:
                    if attempt or str(exc) != "revision_unavailable":
                        raise
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    def committed_trash():
        from retention_service import limits

        return trash_cache.committed(
            lambda _, documents, *history: (
                documents,
                limits(documents[settings.ledger / "ledger.json"]),
            ),
            paths=["ledger.json", "data/trash.json"],
        )

    @app.get("/api/trash")
    def trash_list(request: Request):
        from retention_service import limits

        root = settings.ledger

        def load_trash():
            trash_path = root / "data/trash.json"
            values = limits(read_manifest(root))
            if not trash_path.exists():
                return {trash_path: []}, values
            items = read_json(trash_path)
            if isinstance(items, list) and not items:
                return {trash_path: []}, values
            return load_readonly(root), values

        with capture_snapshot(request) as (lease, previous):
            if previous is not None:
                return snapshot_response(request, previous[1], stale=True)
            documents, values = (
                committed_trash()
                if active_sqlite
                else trash_cache.get(
                    load_trash,
                    locked=lease is not None,
                )
            )
        runtime = (drafts.all(include_discarded=True), statements.all())
        result = retention.listing(
            documents=documents, settings=values, runtime=runtime
        )
        if active_sqlite:
            for item in result["items"]:
                if item["kind"] != "entry":
                    item["version"] = item["removed_at"]
        return snapshot_reply(request, result)

    @app.get("/api/settings/retention")
    def retention_settings(request: Request):
        from retention_service import limits

        value = (
            committed_trash()[1]
            if active_sqlite
            else limits(read_manifest(settings.ledger))
        )
        return conditional_json(request, value)

    def committed_retention():
        from retention_service import history_from_origins, limits

        def build(revision, documents, rows, unrecorded, origins):
            return revision, dict(
                documents=documents,
                lines=rows,
                history=history_from_origins(settings.ledger, origins),
                before=limits(documents[settings.ledger / "ledger.json"]),
            )

        return retention_cache.committed(build, audit=True, entry_origins=True)

    @app.post("/api/settings/retention-preview")
    def retention_preview(body: dict = Body(...)):
        try:
            if active_sqlite:
                _, inputs = committed_retention()
                return retention.preview(body, **inputs)
            with ledger_lock(settings.ledger):
                return retention.preview(body)
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    def prepare_discard(identity, claim_token=None, operation=True):
        with drafts.mutex:
            draft = get(identity, release_expired_claim=False)
            if draft.get("discard_requested"):
                if active_sqlite and draft["discard_requested"] == operation:
                    return
                raise HTTPException(
                    409, "This item is already waiting to move to Trash"
                )
            if draft.get("correction_save") or draft.get("reserved_op"):
                raise HTTPException(
                    409,
                    "Save is in progress; check its result before discarding this item",
                )
            if draft["state"] == "working":
                raise HTTPException(
                    409,
                    "The agent is already working on this item. Discard will be available when it finishes.",
                )
            if draft["state"] == "added" and not draft.get("statement_file"):
                raise HTTPException(
                    409, "Added entries leave the Queue; use the entry inspector"
                )
            if (
                draft.get("claim")
                and datetime.fromisoformat(draft["claim"]["expires_at"])
                > drafts.clock()
            ):
                try:
                    drafts.require_claim(draft, claim_token or "", renew=False)
                except ValueError as exc:
                    raise HTTPException(
                        409,
                        "Another editor holds this item; finish or leave that editor before discarding it",
                    ) from exc
            # Keep ownership until the checked operation moves the item to Trash.
            draft["discard_requested"] = operation
            drafts.put(draft)

    def clear_discard_request(identity, operation=True):
        with drafts.mutex:
            try:
                latest = drafts.get(
                    identity, include_discarded=True, release_expired_claim=False
                )
                if latest.get("discard_requested") == operation:
                    latest.pop("discard_requested")
                    drafts.put(latest)
            except FileNotFoundError:
                pass

    def queue_operation_id(request):
        operation = (
            request.headers.get("x-retention-operation", "") if active_sqlite else ""
        )
        return (
            operation
            if re.fullmatch("[a-f0-9]{32}", operation)
            else secrets.token_hex(16)
        )

    def has_retention_receipt(operation):
        if not active_sqlite:
            return False
        from ledger_writer import store

        return bool(store(settings.ledger).receipts(operation))

    def discard_reply(owner, identity, result):
        if active_sqlite and result.get("replayed"):
            try:
                options = {"release_expired_claim": False} if owner is drafts else {}
                if not owner.get(identity, include_discarded=True, **options).get(
                    "trashed_at"
                ):
                    return JSONResponse({"trashed": False})
            except FileNotFoundError:
                pass  # Permanent removal also keeps the item out of Queue.

    @app.post("/api/retention/operations/{operation_id}")
    def retention_operation(operation_id: str, body: dict = Body(...)):
        prepared = None
        marker = operation_id if active_sqlite else True
        result = None
        try:
            if active_sqlite:
                action = body.get("action")
                if not supported(
                    RETENTION_ACTIONS.get(action) if isinstance(action, str) else None,
                    True,
                ):
                    raise ValueError(
                        "This retention operation needs a format 3 writer."
                    )
            if (
                body.get("action") == "queue-discard"
                and isinstance(body.get("item_id"), str)
                and not has_retention_receipt(operation_id)
            ):
                with drafts.mutex:
                    try:
                        current = drafts.get(
                            body.get("item_id", ""),
                            include_discarded=True,
                            release_expired_claim=False,
                        )
                    except FileNotFoundError:
                        current = None
                    if current and not current.get("trashed_at"):
                        prepare_discard(current["id"], operation=marker)
                        prepared = current["id"]
            if body.get("action") == "delete" and (
                not active_sqlite
                or (
                    isinstance(body.get("entry_id"), str)
                    and body["entry_id"] in worker.receipt_cancellations
                )
            ):
                try:
                    status = (
                        entry_retention(str(body.get("entry_id")))
                        if active_sqlite
                        else retention.eligibility(body.get("entry_id"))
                    )
                except (ValueError, HTTPException):
                    status = None  # A committed retry replays below.
                if (
                    status
                    and status["offered"]
                    and status["version"] == body.get("version")
                ):
                    worker.cancel_receipt(body.get("entry_id"))
            result = worker.call(
                lambda: retention.operate(operation_id, body),
                kind="retention-" + str(body.get("action")),
            )
            worker.wake.set()
            return result
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        finally:
            if prepared and (not active_sqlite or result is None):
                clear_discard_request(prepared, marker)

    @app.delete("/api/drafts/{identity}", status_code=204)
    def discard(identity: str, request: Request, body: dict | None = None):
        # Durable Trash keeps GET safe for an already in-flight poll. All writers
        # still require an active item, so a late autosave cannot resurrect it.
        operation = queue_operation_id(request)
        marker = operation if active_sqlite else True
        claim = (body or {}).get("claim_token")
        prepared = False
        result = None
        try:
            if not has_retention_receipt(operation):
                prepare_discard(identity, claim, marker)
                prepared = True
            result = worker.call(
                lambda: retention.operate(
                    operation,
                    dict(action="queue-discard", item_id=identity),
                    claim_token=(body or {}).get("claim_token", ""),
                ),
                kind="retention-queue-discard",
            )
            return discard_reply(drafts, identity, result)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        finally:
            if prepared and (not active_sqlite or result is None):
                clear_discard_request(identity, marker)

    @app.post("/api/drafts/{identity}/restore")
    def restore(identity: str, request: Request):
        operation = queue_operation_id(request)
        try:
            result = worker.call(
                lambda: retention.operate(
                    operation,
                    dict(action="queue-restore", item_id=identity),
                ),
                kind="retention-queue-restore",
            )
            if active_sqlite:
                try:
                    return public(drafts.get(identity, include_discarded=True))
                except FileNotFoundError:
                    return result
            return public(get(identity))
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    def statement_get(identity, *, replan=False, **kwargs):
        try:
            session = statements.get(identity, **kwargs)
            return statements.replan_pending(session) if replan else session
        except (FileNotFoundError, ValueError):
            raise HTTPException(404, "Unknown statement session")

    @app.get("/api/statements")
    def statement_list(request: Request):

        statements.purge()

        def ledger_metadata(documents=None):
            root = settings.ledger
            if documents is None:
                from store_models import Accounts, Statements as StatementsModel

                accounts_path = root / "data/accounts.json"
                statements_path = root / "data/card-statements.json"
                accounts_doc = read_json(accounts_path)
                statements_doc = read_json(statements_path)
                check_document(accounts_path, accounts_doc, root, model=Accounts)
                check_document(
                    statements_path, statements_doc, root, model=StatementsModel
                )
                return dict(
                    filed=[
                        {k: v for k, v in s.items() if k != "members"}
                        for s in statements_doc
                    ],
                    accounts=list(accounts_doc["accounts"]),
                )
            return dict(
                filed=[
                    {k: v for k, v in s.items() if k != "members"}
                    for s in documents[root / "data/card-statements.json"]
                ],
                accounts=list(documents[root / "data/accounts.json"]["accounts"]),
            )

        for session in statements.all():
            if statements.needs_replan(session):
                try:
                    statements.replan_pending(session, blocking=False)
                except BlockingIOError:
                    break
        # Only revalidation polls may reuse the displayed Statements list.
        with capture_snapshot(
            request, allow_stale="if-none-match" in request.headers
        ) as (lease, previous):
            if previous is not None:
                return snapshot_response(request, previous[1], stale=True)
            metadata = (
                statement_metadata_cache.committed(
                    lambda _, documents, *history: ledger_metadata(documents),
                    paths=["data/accounts.json", "data/card-statements.json"],
                )
                if active_sqlite
                else statement_metadata_cache.get(
                    ledger_metadata, locked=lease is not None
                )
            )
        sessions = statements.all()
        return snapshot_reply(
            request,
            dict(
                **metadata,
                sessions=[
                    s
                    for s in sessions
                    if not s.get("discarded_until")
                    and s["state"] not in ("applied", "already_filed")
                ],
                recoverable=[
                    s
                    for s in sessions
                    if s.get("discarded_until")
                    and not s.get("trashed_at")
                    and not s.get("handover_undone")
                ],
                readers=__import__("statement_readers")
                .Registry(settings.ledger)
                .describe(),
            ),
        )

    @app.get("/api/statements/filed/{end}")
    def filed_statement(end: str, account: str | None = None):
        from reconcile_statement import filed_details

        with committed_reader() as reader:
            root = reader.ledger
            documents = load_readonly(root)
            matches = [
                s
                for s in documents[root / "data/card-statements.json"]
                if s["end"] == end and (account is None or s["account"] == account)
            ]
            if len(matches) > 1:
                raise HTTPException(409, "Choose the statement account.")
            summary = matches[0] if matches else None
            if not summary:
                raise HTTPException(404, "Unknown filed statement")
            return filed_details(root, documents, summary)

    @app.post("/api/statements", status_code=201)
    def create_statement(
        file: UploadFile = File(...),
        upload_id: str = Form(""),
        client_time: str | None = Form(None),
        client_zone: str | None = Form(None),
    ):
        try:
            context = client_context(client_time, client_zone)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        data = file.file.read(UPLOAD_FILE_BYTES + 1)
        if len(data) > UPLOAD_FILE_BYTES:
            raise HTTPException(413, "At most 25 MB per statement")
        try:
            session = statements.create(
                data, file.filename, upload_id or None, **context
            )
        except ValueError as exc:
            raise HTTPException(409 if "cancelled" in str(exc) else 415, str(exc))
        worker.wake.set()
        return session

    @app.get("/api/statements/{identity}")
    def read_statement(identity: str):
        return statement_get(identity, include_discarded=True, replan=True)

    @app.get("/api/statements/{identity}/events")
    def statement_events(
        identity: str, response: Response, after: int = Query(0, ge=0, le=2**63 - 1)
    ):
        statement_get(identity)
        response.headers["Cache-Control"] = "no-store"
        return read_events(statements.folder(identity), after)

    @app.post("/api/statements/{identity}/unlock")
    async def unlock_statement(identity: str, request: Request):
        # Do not use a validation model whose error response could echo a secret.
        statement_get(identity)
        try:
            data = await request.json()
            password = data.get("password") if isinstance(data, dict) else None
            if not isinstance(password, str) or len(password) > 1000:
                raise ValueError("Enter the PDF password.")
            session = statements.unlock(identity, password)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        worker.wake.set()
        return session

    @app.post("/api/statements/{identity}/account")
    def assign_statement(identity: str, body: AccountSelection):
        try:
            session = statements.assign(identity, body.account)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except FileNotFoundError:
            raise HTTPException(404, "Unknown statement session") from None
        worker.wake.set()
        return session

    @app.post("/api/statements/{identity}/mapping")
    def learn_statement(identity: str, body: dict):
        try:
            return statements.learn(identity, body.get("enabled"))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        except FileNotFoundError:
            raise HTTPException(404, "Unknown statement session") from None

    @app.post("/api/statements/{identity}/retry")
    def retry_statement(identity: str):
        with statements.mutex:
            session = statement_get(identity)
            if session["state"] not in ("wrong_file", "couldnt_read", "saved"):
                raise HTTPException(
                    409, "This statement is not waiting for another reading"
                )
            session.pop("failure_reason", None)
            session.pop("reading_run", None)
            session.update(
                state="reading",
                queued_at=now(),
                error=None,
                waiting=None,
                cancelled=False,
                consecutive_timeouts=0,
                generation=session.get("generation", 0) + 1,
            )
            statements.put(session, force=True)
        worker.wake.set()
        return session

    @app.post("/api/statements/{identity}/review")
    def review_statement(identity: str):
        statement_get(identity, replan=True)
        with statements.mutex:
            s = statement_get(identity)
            if s["state"] != "found":
                raise HTTPException(409, "The checklist is not ready.")
            s["state"] = "review"
            statements.put(s)
            return s

    @app.patch("/api/statements/{identity}/rows/{serial}")
    def decide_statement(identity: str, serial: str, body: dict):
        statement_get(identity, replan=True)
        try:
            return statements.decide(identity, serial, body)
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.post("/api/statements/{identity}/apply", status_code=202)
    def apply_statement(identity: str, body: dict | None = None):
        statement_get(identity, replan=True)
        try:
            session = statements.queue_apply(
                identity, revision=(body or {}).get("checklist_revision") or ""
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        worker.wake.set()
        return session

    @app.delete("/api/statements/uploads/{token}", status_code=204)
    def cancel_statement_upload(token: str):
        try:
            statements.cancel_upload(token)
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.post("/api/statements/{identity}/cancel")
    def cancel_statement_apply(identity: str):
        statement_get(identity)
        try:
            return statements.cancel_apply(identity)
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.delete("/api/statements/{identity}", status_code=204)
    def discard_statement(identity: str, request: Request):
        operation = queue_operation_id(request)
        prepared = False
        try:
            if not has_retention_receipt(operation):
                with statements.mutex:
                    saved = statement_get(identity)
                    if saved.get("apply_started") or saved["state"] == "applying":
                        raise HTTPException(409, "The checked apply has started")
                    if identity in statements.discard_pending:
                        raise HTTPException(
                            409, "This statement is already waiting to move to Trash"
                        )
                    statements.discard_pending.add(identity)
                    prepared = True
            result = worker.call(
                lambda: retention.operate(
                    operation,
                    dict(action="queue-discard", item_id=identity),
                ),
                kind="retention-queue-discard",
            )
            return discard_reply(statements, identity, result)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        finally:
            if prepared:
                with statements.mutex:
                    statements.discard_pending.discard(identity)
            worker.wake.set()

    @app.post("/api/statements/{identity}/keep")
    def keep_statement(identity: str):
        # Use the same lock order as handover/restore.
        with drafts.mutex, statements.mutex:
            statements.purge()
            s = statement_get(identity, include_discarded=True)
            if s.get("trashed_at"):
                raise HTTPException(409, "Change the shared time limits in Settings")
            until = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
            if s.get("discarded_until"):
                s["discarded_until"] = until
            elif not s.get("handover_draft") or s["state"] in ("applying", "applied"):
                raise HTTPException(409, "There is no recoverable handover or discard.")
            if s.get("handover_draft"):
                try:
                    draft = drafts.get(s["handover_draft"], include_discarded=True)
                except FileNotFoundError:
                    raise HTTPException(409, "The handover recovery time has ended.")
                if not draft.get("discarded_until") or datetime.fromisoformat(
                    draft["discarded_until"]
                ) <= datetime.now(timezone.utc):
                    raise HTTPException(409, "The handover recovery time has ended.")
                s["handover_until"] = until
                draft["discarded_until"] = until
                drafts.put(draft)
            statements.put(s)
            return s

    @app.post("/api/statements/{identity}/restore")
    def restore_statement(identity: str, request: Request):
        operation = queue_operation_id(request)
        if not active_sqlite:
            statement_get(identity, include_discarded=True)
        result = None
        try:
            result = worker.call(
                lambda: retention.operate(
                    operation,
                    dict(action="queue-restore", item_id=identity),
                ),
                kind="retention-queue-restore",
            )
            s = statements.get(identity, include_discarded=active_sqlite)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        except FileNotFoundError:
            if active_sqlite:
                return result
            raise HTTPException(404, "The recovery time has ended.")
        worker.wake.set()
        return s

    @app.post("/api/drafts/{identity}/statements", status_code=201)
    def handover_statement(identity: str):
        with drafts.mutex, statements.mutex:
            d = get(identity)
            if d.get("handover_session"):
                return statement_get(d["handover_session"])
            if d["state"] == "working" or d.get("claim"):
                raise HTTPException(
                    409,
                    "Release the hand form or wait for the draft to finish reading.",
                )
            file = next(
                (f for f in d["files"] if f["id"] == d.get("statement_file")), None
            )
            if not file:
                raise HTTPException(409, "This draft has no recognised statement.")
            session = statements.create(
                (drafts.folder(identity) / "files" / file["name"]).read_bytes(),
                file["original_name"],
                client_time=d["client_time"],
                client_zone=d["client_zone"],
            )
            session["handover_draft"] = identity
            session["handover_until"] = (
                datetime.now(timezone.utc) + timedelta(hours=24)
            ).isoformat()
            statements.put(session)
            d["handover_session"] = session["id"]
            d["discarded_until"] = session["handover_until"]
            drafts.put(d)
        worker.wake.set()
        return session

    @app.api_route("/{path:path}", methods=["GET", "HEAD"])
    def static(path: str, request: Request):
        dash = settings.application / "review-dashboard"
        parts = Path(path).parts
        if any(part.startswith(".") for part in parts):
            raise HTTPException(404)
        probe = (
            request.method == "HEAD" and request.query_params.get("availability") == "1"
        )
        is_bill = False
        is_statement = False
        if path.startswith("data/"):
            base = public_data(settings.dashboard_data)
            target = base / path.removeprefix("data/")
            allowed = target.resolve().is_relative_to(base.resolve())
        else:
            base = dash / "dist"
            target = base / path
            if path == "bills" or path.startswith("bills/"):
                is_bill = True
                # Dashboard builds can use short-lived exports. Resolve evidence
                # against the selected ledger, independently of the build.
                from statement_reading import safe_source

                try:
                    target = safe_source(
                        settings.ledger, settings.ledger / "Bills" / Path(*parts[1:])
                    )
                except (OSError, ValueError):
                    if not probe:
                        raise HTTPException(404) from None
                    allowed = False
                else:
                    allowed = True
            elif path.startswith("statements/") and Path(path).suffix.lower() in (
                ".xls",
                ".xlsx",
            ):
                is_statement = True
                name = parts[1] if len(parts) == 2 else ""
                link = base / "statements" / name
                allowed = (
                    bool(name)
                    and Path(name).suffix.lower() in (".xls", ".xlsx")
                    and link.is_symlink()
                    and link.resolve() == (settings.ledger / name).resolve()
                    and not (settings.ledger / name).is_symlink()
                )
            else:
                allowed = target.resolve().is_relative_to(base.resolve())
        if probe and (is_bill or is_statement):
            return Response(
                status_code=204,
                headers={
                    "Cache-Control": "private, no-store",
                    "X-Evidence-Available": "yes"
                    if allowed and target.is_file()
                    else "no",
                },
            )
        if target.is_dir():
            target = target / "index.html"
            allowed = allowed and target.resolve().is_relative_to(base.resolve())
        if not allowed or not target.is_file():
            raise HTTPException(404)
        if path.startswith("data/"):
            # A save's rebuild replaces these small files while they are served. Read one
            # opened version, so its length and bytes always agree (FileResponse stats the
            # path, then opens it again).
            headers = {"Cache-Control": "no-store"}
            if path == "data/dashboard.json.gz":
                headers["Vary"] = "Accept-Encoding, X-Dashboard-Wire"
                canonical_v1 = settings.dashboard_data / "app/data/dashboard.json"
                if (
                    request.headers.get("x-dashboard-wire", "").strip() != "2"
                    and canonical_v1.is_file()
                ):
                    try:
                        raw = canonical_v1.read_bytes()
                    except FileNotFoundError:
                        raise HTTPException(404) from None
                    return Response(
                        compress(raw, compresslevel=6),
                        media_type="application/gzip",
                        headers=headers,
                    )
            try:
                content = target.read_bytes()
            except FileNotFoundError:
                raise HTTPException(404)
            return Response(
                content,
                media_type=mimetypes.guess_type(target.name)[0] or "text/plain",
                headers=headers,
            )
        if is_bill or is_statement:
            if request.query_params.get("preview") == "table":
                if (
                    target.suffix.lower() not in (".xls", ".xlsx", ".csv")
                    or target.stat().st_size > 25_000_000
                ):
                    raise HTTPException(422, "Preview unavailable")
                from statement_reading import extract

                try:
                    tables = extract(target, None, render_images=False)["tables"]
                    sheets = [
                        dict(
                            name=name,
                            rows=[
                                [
                                    str(c)[:200] if c is not None else ""
                                    for c in row[:16]
                                ]
                                for row in table[:50]
                            ],
                            total=len(table),
                            columns=max(map(len, table), default=0),
                        )
                        for name, table in list(tables.items())[:4]
                    ]
                except Exception:
                    raise HTTPException(422, "Preview unavailable") from None
                return JSONResponse(
                    {"sheets": sheets, "total": len(tables)},
                    headers={"Cache-Control": "private, no-store"},
                )
            if is_bill and request.query_params.get("thumb", "").lower() in TRUE_QUERY:
                resolved_media_type = (
                    mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                )
                thumb_resp = thumbnail_response(
                    request,
                    target,
                    resolved_media_type,
                    cache_control="private, no-cache",
                )
                if thumb_resp is not None:
                    return thumb_resp
            return static_file_response(
                request,
                target,
                cache_control="private, no-cache",
                precompressed=False,
            )
        rel = target.resolve().relative_to(base.resolve())
        is_hashed_asset = len(rel.parts) >= 2 and rel.parts[0] == "assets"
        return static_file_response(
            request,
            target,
            cache_control=(
                "public, max-age=31536000, immutable" if is_hashed_asset else "no-cache"
            ),
            precompressed=not target.name.endswith((".br", ".gz")),
        )

    route_timing.install(app, settings.base_path)
    return app


if __name__ == "__main__":
    import uvicorn

    config = Settings.from_env()
    app = create_app(config)

    class Server(uvicorn.Server):
        async def shutdown(self, sockets=None):
            app.state.drafts.save_progress.close()
            await super().shutdown(sockets)

    Server(uvicorn.Config(app, host="127.0.0.1", port=config.port)).run()
