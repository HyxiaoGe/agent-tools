from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

import anyio
import structlog

logger = structlog.get_logger()


def now() -> str:
    return datetime.now(UTC).isoformat()


REQUEST_FIELDS = frozenset(
    {
        "request_id",
        "app_id",
        "subject",
        "principal_type",
        "authorized_party",
        "auth_method",
        "scene",
        "correlation_id",
        "entry",
        "requested_model",
        "model",
        "generation_id",
        "outcome",
        "error_code",
        "duration_ms",
        "credential_alias",
        "credential_resource_id",
        "output_size",
        "artifact_app_id",
        "artifact_subject",
        "price_version",
    }
)
ATTEMPT_FIELDS = frozenset(
    {
        "model",
        "provider",
        "credential_alias",
        "credential_resource_id",
        "outcome",
        "http_status",
        "upstream_request_id",
        "duration_ms",
        "estimated_cost_cny",
        "estimated_cost_usd",
        "price_version",
        "output_size",
        "input_images",
        "generated_images",
        "prompt_tokens",
        "output_tokens",
        "image_tokens",
        "reasoning_tokens",
        "total_tokens",
    }
)


_PRUNE_INTERVAL = 86400.0
_PRUNE_BATCH_SIZE = 500
_PRUNE_MORE_DELAY = 5.0
_PRUNE_RETRY_DELAY = 60.0


class UsageStore:
    """SQLite WAL 记录；提交上游前先落盘，容器重启仍能识别悬而未决的尝试。"""

    def __init__(self, path: str, retention_days: int = 90):
        self.path = path
        self.retention_days = max(90, retention_days)
        self._lock = threading.Lock()
        self._initialized = False
        self._last_prune = 0.0

    def _connect(self, *, allow_prune: bool = True):
        # 同进程串行化初始化/写入；跨进程依靠 SQLite 的短锁等待。
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=0.15)
        try:
            self._prepare(db, allow_prune=allow_prune)
        except BaseException:
            db.close()
            raise
        return db

    def _prepare(self, db, *, allow_prune: bool = True) -> None:
        db.execute("PRAGMA foreign_keys=ON")
        if not self._initialized:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS requests (
                    request_id TEXT PRIMARY KEY, app_id TEXT NOT NULL, started_at TEXT NOT NULL,
                    outcome TEXT NOT NULL DEFAULT 'pending', data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS request_app_date ON requests(app_id, started_at);
                CREATE INDEX IF NOT EXISTS request_started_at ON requests(started_at);
                CREATE TABLE IF NOT EXISTS attempts (
                    attempt_id TEXT PRIMARY KEY, request_id TEXT NOT NULL REFERENCES requests(request_id) ON DELETE CASCADE,
                    started_at TEXT NOT NULL, outcome TEXT NOT NULL DEFAULT 'submitted', data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS attempt_request ON attempts(request_id);
            """)
            db.commit()
            self._initialized = True
        if allow_prune and (not self._last_prune or time.monotonic() - self._last_prune >= _PRUNE_INTERVAL):
            # 先推进时间戳再按小批量清理：单批最多删 500 条（走索引仅毫秒级），历史积压分批平滑排空，避免超时或启动崩溃循环。
            now_mono = time.monotonic()
            self._last_prune = now_mono
            cutoff = (datetime.now(UTC) - timedelta(days=self.retention_days)).isoformat()
            try:
                cur = db.execute(
                    "DELETE FROM requests WHERE rowid IN (SELECT rowid FROM requests WHERE started_at < ? LIMIT ?)",
                    (cutoff, _PRUNE_BATCH_SIZE),
                )
                db.commit()
                if cur.rowcount >= _PRUNE_BATCH_SIZE:
                    self._last_prune = now_mono - _PRUNE_INTERVAL + _PRUNE_MORE_DELAY
            except Exception as exc:
                self._last_prune = now_mono - _PRUNE_INTERVAL + _PRUNE_RETRY_DELAY
                with suppress(sqlite3.Error):
                    db.rollback()
                logger.warning("usage_prune_failed", error=type(exc).__name__)

    async def _run(self, operation, *, allow_prune: bool = True):
        def run():
            if not self._lock.acquire(timeout=0.15):
                raise OSError("Usage store is busy")
            try:
                db = self._connect(allow_prune=allow_prune)
                try:
                    with db:
                        return operation(db)
                finally:
                    db.close()
            finally:
                self._lock.release()

        with anyio.fail_after(0.5):
            return await anyio.to_thread.run_sync(run, abandon_on_cancel=True)

    async def _run_read(self, operation, *, timeout: float = 5.0):
        """WAL 只读连接不走进程内写锁 _lock，避免长 summary 查询与生图落盘或健康检查互相阻塞。"""
        if not self._initialized:
            await self._run(lambda _db: None, allow_prune=False)

        def read_only():
            db = sqlite3.connect(self.path, timeout=0.5)
            try:
                db.execute("PRAGMA query_only=ON")
                return operation(db)
            finally:
                db.close()

        with anyio.fail_after(timeout):
            return await anyio.to_thread.run_sync(read_only, abandon_on_cancel=True)

    async def begin(self, record: dict) -> None:
        safe = {k: v for k, v in record.items() if k in REQUEST_FIELDS}
        await self._run(
            lambda db: db.execute(
                "INSERT INTO requests(request_id, app_id, started_at, data) VALUES(?,?,?,?)",
                (safe["request_id"], safe["app_id"], now(), json.dumps(safe, ensure_ascii=False)),
            )
        )

    async def start_attempt(self, request_id: str, record: dict) -> str:
        attempt_id = str(uuid.uuid4())
        safe = {k: v for k, v in record.items() if k in ATTEMPT_FIELDS}
        await self._run(
            lambda db: db.execute(
                "INSERT INTO attempts(attempt_id, request_id, started_at, data) VALUES(?,?,?,?)",
                (attempt_id, request_id, now(), json.dumps(safe, ensure_ascii=False)),
            )
        )
        return attempt_id

    async def _finish_row(self, table: str, key: str, record_id: str, record: dict, allowed: frozenset) -> None:
        safe = {k: v for k, v in record.items() if k in allowed}

        def update(db):
            row = db.execute(f"SELECT data FROM {table} WHERE {key}=?", (record_id,)).fetchone()
            if row is None:
                raise ValueError("Usage record not found")
            data = {**json.loads(row[0]), **safe}
            db.execute(
                f"UPDATE {table} SET outcome=?, data=? WHERE {key}=?",
                (data["outcome"], json.dumps(data, ensure_ascii=False), record_id),
            )

        await self._run(update)

    async def finish_attempt(self, attempt_id: str, record: dict) -> None:
        await self._finish_row("attempts", "attempt_id", attempt_id, record, ATTEMPT_FIELDS)

    async def finish(self, request_id: str, record: dict) -> None:
        await self._finish_row("requests", "request_id", request_id, record, REQUEST_FIELDS)

    async def summary(self, app_id: str, *, since: str | None = None, until: str | None = None) -> dict:
        def query(db):
            where, args = "app_id=?", [app_id]
            if since:
                where += " AND started_at>=?"
                args.append(since)
            if until:
                where += " AND started_at<?"
                args.append(until)
            requests = db.execute(f"SELECT data,outcome FROM requests WHERE {where}", args).fetchall()
            attempts = db.execute(
                f"SELECT a.data,a.outcome FROM attempts a JOIN requests r USING(request_id) WHERE {where.replace('started_at', 'r.started_at')}",
                args,
            ).fetchall()
            return requests, attempts

        if not self._last_prune or time.monotonic() - self._last_prune >= _PRUNE_INTERVAL:
            with suppress(Exception):
                await self._run(lambda _db: None, allow_prune=True)
        requests, attempts = await self._run_read(query, timeout=5.0)
        records = [dict(json.loads(row), outcome=outcome) for row, outcome in requests]
        upstream = [dict(json.loads(row), outcome=outcome) for row, outcome in attempts]
        uncertain = sum(r["outcome"] in {"submitted", "timeout", "cancelled", "transport_error"} for r in upstream)
        unpriced = sum(
            r["outcome"] == "response" and r.get("http_status") == 200 and r.get("estimated_cost_cny") is None
            for r in upstream
        )
        cost = sum(
            (Decimal(r["estimated_cost_cny"]) for r in upstream if r.get("estimated_cost_cny") is not None),
            Decimal("0"),
        )
        cost_usd = sum(
            (Decimal(r["estimated_cost_usd"]) for r in upstream if r.get("estimated_cost_usd") is not None),
            Decimal("0"),
        )
        groups = {}
        for record in records:
            group = groups.setdefault(
                (record.get("scene", "unspecified"), record.get("model") or record.get("requested_model")),
                {"requests": 0, "generated_images": 0, "cache_hits": 0},
            )
            group["requests"] += 1
            group["cache_hits"] += record["outcome"] == "cached"
            group["generated_images"] += bool(record.get("generation_id") and record["outcome"] != "cached")
        return {
            "app_id": app_id,
            "since": since,
            "until": until,
            "requests": len(records),
            "generated_images": sum(bool(r.get("generation_id") and r["outcome"] != "cached") for r in records),
            "cache_hits": sum(r["outcome"] == "cached" for r in records),
            "successful_requests": sum(r["outcome"] in {"success", "cached"} for r in records),
            "errors": sum(r["outcome"] == "error" for r in records),
            "cancelled": sum(r["outcome"] == "cancelled" for r in records),
            "incomplete_requests": sum(r["outcome"] == "pending" for r in records),
            "upstream_attempts": len(upstream),
            "potentially_billable_attempts": uncertain,
            "unpriced_response_attempts": unpriced,
            "estimate_complete": not uncertain and not unpriced,
            "estimated_cost_cny": format(cost, ".2f"),
            "estimated_cost_usd": format(cost_usd, ".4f"),
            "cost_kind": "list_price_estimate",
            "breakdown": [{"scene": scene, "model": model, **counts} for (scene, model), counts in groups.items()],
        }

    async def ping(self) -> bool:
        return await self._run_read(lambda db: db.execute("SELECT 1").fetchone()[0], timeout=0.5) == 1


@lru_cache(maxsize=32)
def usage_store(path: str, retention_days: int = 90) -> UsageStore:
    return UsageStore(path, retention_days)


def ark_estimate(payload: dict, response: dict) -> dict:
    """仅估算已知方舟出图价格；未知供应商或缺失像素不猜测为零。"""
    model = str(payload.get("model", ""))
    images = response.get("data")
    if not isinstance(images, list) or not images:
        return {}
    refs = payload.get("image")
    inputs = len(refs) if isinstance(refs, list) else int(bool(refs))
    total = Decimal("0")
    for image in images:
        if not isinstance(image, dict) or not (image.get("b64_json") or image.get("url")):
            return {}
        if "5-0-flash" in model:
            price = Decimal(".12")
        elif "5-0-lite" in model or model == "doubao-seedream-5-0-260128":
            price = Decimal(".22")
        elif "5-0-pro" in model:
            size = image.get("size") or payload.get("size")
            try:
                w, h = map(int, size.split("x"))
                if w <= 0 or h <= 0:
                    return {}
            except (AttributeError, TypeError, ValueError):
                return {}
            price = Decimal(".30") if w * h <= 2_610_000 else Decimal(".60")
        elif "4-5" in model:
            price = Decimal(".25")
        elif "4-0" in model:
            price = Decimal(".20")
        else:
            return {}
        total += price
    if "5-0-pro" in model:
        total += Decimal(".02") * max(0, inputs - 1)
    return {
        "estimated_cost_cny": str(total),
        "price_version": "ark-2026-10-23",
        "input_images": inputs,
        "generated_images": len(images),
        "output_size": images[0].get("size") or payload.get("size"),
    }


USD_TO_CNY = Decimal("7.20")
MILLION = Decimal("1000000")

# (input $/1M, text_or_reasoning $/1M, image_output $/1M, default_image_tokens_1k)
_GEMINI_RATES: tuple[tuple[tuple[str, ...], Decimal, Decimal, Decimal, int], ...] = (
    (("gemini-nano-banana-3",), Decimal("1.50"), Decimal("7.50"), Decimal("30.00"), 1120),
    (("gemini-3-pro-image", "nano-banana-pro"), Decimal("2.00"), Decimal("12.00"), Decimal("120.00"), 1120),
    (("gemini-nano-banana-2.1", "gemini-3.1-flash-image"), Decimal("0.50"), Decimal("3.00"), Decimal("60.00"), 1120),
    (("gemini-2.5-flash-image",), Decimal("0.30"), Decimal("2.50"), Decimal("30.00"), 1290),
)


def _has_gemini_image(response: dict) -> bool:
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return False
    msg = choices[0].get("message")
    images = msg.get("images") if isinstance(msg, dict) else None
    if not isinstance(images, list):
        return False
    return any(
        isinstance(img, dict) and str(img.get("image_url", {}).get("url", "")).startswith("data:") for img in images
    )


def gemini_estimate(model: str, response: dict) -> dict:
    """按 Gemini API 官方 token 单价估算（LiteLLM 返回 image_tokens / reasoning_tokens 时按实计，否则按 1K 单张默认 token 计）。"""
    if not _has_gemini_image(response):
        return {}
    in_rate, text_rate, img_rate, default_img_tokens = Decimal("1.50"), Decimal("7.50"), Decimal("30.00"), 1120
    for prefixes, ir, tr, imr, dtok in _GEMINI_RATES:
        if any(model.startswith(p) for p in prefixes):
            in_rate, text_rate, img_rate, default_img_tokens = ir, tr, imr, dtok
            break

    usage = response.get("usage")
    token_fields: dict[str, int] = {}
    if isinstance(usage, dict):
        prompt_tokens = usage.get("prompt_tokens") if type(usage.get("prompt_tokens")) is int else 0
        comp_tokens = usage.get("completion_tokens") if type(usage.get("completion_tokens")) is int else 0
        total_tokens = usage.get("total_tokens") if type(usage.get("total_tokens")) is int else 0
        details = usage.get("completion_tokens_details")
        if isinstance(details, dict):
            img_tokens = details.get("image_tokens") if type(details.get("image_tokens")) is int else 0
            reason_tokens = details.get("reasoning_tokens") if type(details.get("reasoning_tokens")) is int else 0
            text_tokens = details.get("text_tokens") if type(details.get("text_tokens")) is int else 0
        else:
            img_tokens, reason_tokens, text_tokens = 0, 0, 0
        effective_img_tokens = img_tokens or default_img_tokens
        effective_text_tokens = (reason_tokens + text_tokens) or max(0, comp_tokens - effective_img_tokens)
        usd = (
            Decimal(prompt_tokens) * in_rate
            + Decimal(effective_text_tokens) * text_rate
            + Decimal(effective_img_tokens) * img_rate
        ) / MILLION
        for k, v in (
            ("prompt_tokens", prompt_tokens),
            ("output_tokens", comp_tokens),
            ("image_tokens", img_tokens),
            ("reasoning_tokens", reason_tokens),
            ("total_tokens", total_tokens),
        ):
            if v:
                token_fields[k] = v
    else:
        usd = Decimal(default_img_tokens) * img_rate / MILLION

    cny = (usd * USD_TO_CNY).quantize(Decimal("0.0001"))
    return {
        "estimated_cost_usd": format(usd.quantize(Decimal("0.000001")), "f"),
        "estimated_cost_cny": format(cny, "f"),
        "price_version": "gemini-2026-12-12",
        "generated_images": 1,
        **token_fields,
    }


def qwen_estimate(payload: dict, response: dict) -> dict:
    """估算百炼 Qwen-Image 1K 同步出图价格。"""
    try:
        content = response["output"]["choices"][0]["message"]["content"]
        has_image = any(isinstance(part, dict) and part.get("image") for part in content)
    except (KeyError, IndexError, TypeError):
        has_image = False
    if not has_image:
        return {}
    model = str(payload.get("model", ""))
    if model == "qwen-image-3.0-pro":
        price = Decimal("0.25")
    elif model == "qwen-image-3.0":
        price = Decimal("0.15")
    else:
        return {}
    return {
        "estimated_cost_cny": str(price),
        "price_version": "dashscope-2026-12-12",
        "generated_images": 1,
    }
