import asyncio
import csv
import datetime
import imaplib
import io
import json
import os
import re
import shutil
import socket
import ssl
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import aiohttp
import certifi
from aiohttp import web

from hidemyemail_generator.hidemyemail import HideMyEmail
from hidemyemail_generator.inbox import (
    ADDRESS_COLUMNS,
    ADDRESS_STATES,
    DEFAULT_DB_FILE,
    DEFAULT_FOLDER,
    DEFAULT_INBOX_CONFIG_FILE,
    InboxConfig,
    connect_db,
    count_addresses,
    count_addresses_since,
    count_unread,
    create_batch,
    delete_batch,
    delete_local_address,
    delete_message,
    get_batch,
    get_message,
    get_setting,
    insert_message,
    list_addresses,
    list_batches,
    list_messages,
    load_config,
    mark_address,
    mark_messages_read,
    mask_account,
    save_config,
    set_address_metadata,
    set_batch_state,
    set_setting,
    sync_inbox,
    upsert_address,
    utc_now,
)
from hidemyemail_generator.main import (
    DEFAULT_COOKIE_FILENAME,
    DEFAULT_EMAIL_FILENAME,
    DEFAULT_HME_NOTE,
    DEFAULT_REGION,
    RATE_LIMIT_PER_WINDOW,
    RATE_LIMIT_WINDOW_SECONDS,
    RichHideMyEmail,
    _address_payload,
    _batch_payload,
    _capture_cookie,
    _icloud_timestamp,
    _message_payload,
    account_summary,
    bridge_error,
    fetch_account_info,
    load_cookie_context,
)

STATIC_DIR = Path(__file__).resolve().parent / "web"
RATE_LIMIT_ERROR_CODES = {"-41015", "41015"}
COOLDOWN_BUFFER_SECONDS = 2 * 60
DEFAULT_COOLDOWN_SECONDS = RATE_LIMIT_WINDOW_SECONDS + COOLDOWN_BUFFER_SECONDS
RETRY_COOLDOWN_SECONDS = 3 * 60


@dataclass
class BatchRuntime:
    task: Optional[asyncio.Task] = None
    status_message: str = ""
    cooldown_until: Optional[str] = None
    last_error: Optional[str] = None
    auth_expired: bool = False


class WebServerState:
    def __init__(
        self,
        cookie_file: str = DEFAULT_COOKIE_FILENAME,
        db_file: str = DEFAULT_DB_FILE,
        inbox_config_file: str = DEFAULT_INBOX_CONFIG_FILE,
        output_file: str = DEFAULT_EMAIL_FILENAME,
        region: str = DEFAULT_REGION,
    ):
        self.default_cookie_file = cookie_file
        self.default_region = region
        self.cookie_file = cookie_file
        self.db_file = db_file
        self.inbox_config_file = inbox_config_file
        self.output_file = output_file
        self.region = region
        self.accounts_dir = Path(cookie_file).resolve().parent / "accounts"
        self.accounts_index_file = self.accounts_dir / "accounts.json"
        self.active_account_id = "default"
        self.cached_account: Optional[dict] = None
        self.cached_account_error: Optional[str] = None
        self.capture_task: Optional[asyncio.Task] = None
        self.capture_last_result: Optional[dict] = None
        self.bg_sync_task: Optional[asyncio.Task] = None
        self.batch_runtimes: dict[str, BatchRuntime] = {}
        self._restore_active_account()

    def db(self):
        return connect_db(self.db_file)

    def _load_extra_accounts(self) -> list[dict[str, Any]]:
        if not self.accounts_index_file.exists():
            return []
        try:
            data = json.loads(self.accounts_index_file.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save_extra_accounts(self, accounts: list[dict[str, Any]]) -> None:
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        self.accounts_index_file.write_text(
            json.dumps(accounts, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def list_accounts(self) -> list[dict[str, Any]]:
        inbox_meta = _inbox_meta(self.inbox_config_file)
        default_entry = {
            "id": "default",
            "name": "Tài khoản chính",
            "cookie_file": self.default_cookie_file,
            "region": self.default_region,
            "apple_id": "",
            "receiving_address": inbox_meta.get("receiving_address") or "",
            "is_default": True,
        }
        items = [default_entry]
        for acc in self._load_extra_accounts():
            items.append(
                {
                    "receiving_address": "",
                    **acc,
                    "is_default": False,
                }
            )
        for item in items:
            p = Path(item["cookie_file"])
            item["has_cookie"] = p.exists() and p.stat().st_size > 0
            item["is_active"] = item["id"] == self.active_account_id
            if item["is_active"] and self.cached_account:
                item["apple_id"] = self.cached_account.get("apple_id") or item.get("apple_id") or ""
        return items

    def get_account(self, account_id: Optional[str] = None) -> dict[str, Any]:
        target_id = account_id or self.active_account_id or "default"
        accounts = self.list_accounts()
        for acc in accounts:
            if acc["id"] == target_id:
                return acc
        return accounts[0]

    def account_name_map(self) -> dict[str, str]:
        return {acc["id"]: acc["name"] for acc in self.list_accounts()}

    def _restore_active_account(self) -> None:
        try:
            conn = self.db()
            try:
                saved_id = get_setting(conn, "active_account_id", "default")
            finally:
                conn.close()
        except Exception:
            saved_id = "default"
        if saved_id and saved_id != "default":
            for acc in self._load_extra_accounts():
                if acc.get("id") == saved_id:
                    self.active_account_id = saved_id
                    self.cookie_file = acc["cookie_file"]
                    self.region = acc.get("region") or self.default_region
                    return

    def switch_account(self, account_id: str) -> Optional[dict[str, Any]]:
        for acc in self.list_accounts():
            if acc["id"] == account_id:
                self.active_account_id = account_id
                self.cookie_file = acc["cookie_file"]
                self.region = acc.get("region") or self.default_region
                self.cached_account = None
                self.cached_account_error = None
                conn = self.db()
                try:
                    set_setting(conn, "active_account_id", account_id)
                finally:
                    conn.close()
                return acc
        return None

    async def shutdown(self) -> None:
        for runtime in self.batch_runtimes.values():
            if runtime.task and not runtime.task.done():
                runtime.task.cancel()
        if self.capture_task and not self.capture_task.done():
            self.capture_task.cancel()
        if self.bg_sync_task and not self.bg_sync_task.done():
            self.bg_sync_task.cancel()


STATE_KEY = web.AppKey("state", WebServerState)


def _is_local_origin(origin: str) -> bool:
    try:
        parsed = urlparse(origin)
    except Exception:
        return False
    return parsed.hostname in ("127.0.0.1", "localhost", "::1")


@web.middleware
async def local_origin_middleware(request: web.Request, handler):
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("Origin")
        if origin and not _is_local_origin(origin):
            return web.json_response(
                {"ok": False, "error": "Forbidden cross-origin request"},
                status=403,
            )
    return await handler(request)


def _json_error(message: str, status: int = 400, **extra: Any) -> web.Response:
    payload: dict[str, Any] = {"ok": False, "error": message}
    payload.update(extra)
    return web.json_response(payload, status=status)


def _db_counts(conn) -> dict[str, int]:
    rows = conn.execute(
        "SELECT state, COUNT(*) AS n FROM addresses GROUP BY state"
    ).fetchall()
    by_state = {row["state"]: int(row["n"]) for row in rows}
    total = sum(by_state.values())
    codes_row = conn.execute(
        "SELECT COUNT(*) AS n FROM messages WHERE code IS NOT NULL AND code != ''"
    ).fetchone()
    return {
        "total": total,
        "unused": by_state.get("unused", 0),
        "used": by_state.get("used", 0),
        "trash": by_state.get("trash", 0),
        "unread_messages": count_unread(conn),
        "codes_count": int(codes_row["n"]) if codes_row else 0,
    }


def _quota_info(conn, account_id: Optional[str] = None) -> dict[str, Any]:
    since = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(seconds=RATE_LIMIT_WINDOW_SECONDS)
    ).isoformat()
    used = count_addresses_since(conn, since, account_id=account_id)
    return {
        "account_id": account_id or "default",
        "used_in_window": used,
        "limit_estimate": RATE_LIMIT_PER_WINDOW,
        "remaining_estimate": max(0, RATE_LIMIT_PER_WINDOW - used),
        "window_seconds": RATE_LIMIT_WINDOW_SECONDS,
    }


def _address_owner_id(conn, email: str, fallback: str = "default") -> str:
    row = conn.execute(
        "SELECT account_id FROM addresses WHERE email = ?", (email,)
    ).fetchone()
    if row and row["account_id"]:
        return str(row["account_id"])
    return fallback


def _read_raw_inbox_config(config_file: str) -> Optional[dict[str, Any]]:
    path = Path(config_file)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _inbox_meta(config_file: str) -> dict[str, Any]:
    raw = _read_raw_inbox_config(config_file)
    if not raw:
        return {"configured": False, "provider": None, "masked_account": None}

    provider = raw.get("provider") or ("imap" if raw.get("host") else None)
    if provider == "cloudflare_worker" and raw.get("worker_url"):
        addr = raw.get("receiving_address") or raw.get("worker_url")
        return {
            "configured": True,
            "provider": "cloudflare_worker",
            "masked_account": addr,
            "worker_url": raw.get("worker_url"),
            "receiving_address": raw.get("receiving_address") or "",
        }
    try:
        cfg = load_config(config_file)
        return {
            "configured": True,
            "provider": "imap",
            "masked_account": mask_account(cfg.username),
            "host": cfg.host,
            "folder": cfg.folder,
        }
    except Exception:
        return {"configured": False, "provider": None, "masked_account": None}


async def _refresh_account(state: WebServerState, force: bool = False) -> None:
    if not force and (state.cached_account is not None or state.cached_account_error is not None):
        return
    if not Path(state.cookie_file).exists() or Path(state.cookie_file).stat().st_size == 0:
        state.cached_account = None
        state.cached_account_error = "Chưa có file cookies.txt"
        return
    try:
        raw = await fetch_account_info(state.cookie_file, state.region)
    except Exception as exc:
        state.cached_account = None
        state.cached_account_error = str(exc)
        return

    if "error" in raw:
        state.cached_account = None
        state.cached_account_error = str(raw["error"])
    else:
        state.cached_account = account_summary(raw)
        state.cached_account_error = None


async def handle_index(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(STATIC_DIR / "index.html")


async def handle_status(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    force_refresh = request.query.get("refresh") in ("1", "true", "yes")
    await _refresh_account(state, force=force_refresh)

    conn = state.db()
    try:
        counts = _db_counts(conn)
        quota = _quota_info(conn, account_id=state.active_account_id)
    finally:
        conn.close()

    capture_running = bool(state.capture_task and not state.capture_task.done())
    return web.json_response(
        {
            "ok": True,
            "region": state.region,
            "active_account_id": state.active_account_id,
            "accounts_count": len(state.list_accounts()),
            "cookie_exists": Path(state.cookie_file).exists()
            and Path(state.cookie_file).stat().st_size > 0,
            "account": state.cached_account,
            "account_error": state.cached_account_error,
            "counts": counts,
            "quota": quota,
            "inbox": _inbox_meta(state.inbox_config_file),
            "capture_running": capture_running,
            "capture_last_result": state.capture_last_result,
        }
    )


def _slugify_account_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug[:32] or "acc"


async def handle_list_accounts(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    items = []
    for acc in state.list_accounts():
        items.append(
            {
                "id": acc["id"],
                "name": acc["name"],
                "region": acc["region"],
                "apple_id": acc.get("apple_id") or "",
                "receiving_address": acc.get("receiving_address") or "",
                "has_cookie": acc["has_cookie"],
                "is_active": acc["is_active"],
                "is_default": acc["is_default"],
            }
        )
    return web.json_response(
        {"ok": True, "active_account_id": state.active_account_id, "accounts": items}
    )


async def handle_accounts_matrix(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    check_live = request.query.get("check") in ("1", "true", "yes")
    accounts = state.list_accounts()

    conn = state.db()
    try:
        per_acc_counts = {
            row["account_id"]: int(row["n"])
            for row in conn.execute(
                "SELECT account_id, COUNT(*) AS n FROM addresses GROUP BY account_id"
            ).fetchall()
        }
        per_acc_quota = {
            acc["id"]: _quota_info(conn, account_id=acc["id"]) for acc in accounts
        }
        per_acc_latest = {
            acc["id"]: _latest_address_created_at(conn, account_id=acc["id"])
            for acc in accounts
        }
    finally:
        conn.close()

    async def _inspect_one(acc: dict[str, Any]) -> dict[str, Any]:
        aid = acc["id"]
        quota = per_acc_quota[aid]
        latest = per_acc_latest[aid]
        next_available_at = None
        if quota["remaining_estimate"] == 0 and latest is not None:
            until = latest + datetime.timedelta(
                seconds=RATE_LIMIT_WINDOW_SECONDS + COOLDOWN_BUFFER_SECONDS
            )
            if until > datetime.datetime.now(datetime.timezone.utc):
                next_available_at = until.isoformat()

        entry: dict[str, Any] = {
            "id": aid,
            "name": acc["name"],
            "region": acc["region"],
            "apple_id": acc.get("apple_id") or "",
            "receiving_address": acc.get("receiving_address") or "",
            "has_cookie": acc["has_cookie"],
            "is_active": acc["is_active"],
            "is_default": acc["is_default"],
            "address_count": per_acc_counts.get(aid, 0),
            "limit_cap": 700,
            "quota": quota,
            "next_available_at": next_available_at,
            "cookie_status": "missing" if not acc["has_cookie"] else "unknown",
            "forward_to": "",
            "icloud_count": None,
        }

        if check_live and acc["has_cookie"]:
            try:
                raw_info = await fetch_account_info(acc["cookie_file"], acc["region"])
                if "error" in raw_info:
                    entry["cookie_status"] = "expired"
                else:
                    summary = account_summary(raw_info)
                    entry["cookie_status"] = "live"
                    entry["apple_id"] = summary.get("apple_id") or entry["apple_id"]
                    async with RichHideMyEmail(
                        cookie_file=acc["cookie_file"],
                        no_output_file=True,
                        region=acc["region"],
                    ) as client:
                        hme_res = await client.list_email()
                        if hme_res and hme_res.get("success"):
                            result = hme_res.get("result") or {}
                            entry["forward_to"] = result.get("selectedForwardTo") or ""
                            entry["icloud_count"] = len(result.get("hmeEmails") or [])
            except Exception:
                entry["cookie_status"] = "expired"

        return entry

    matrix = await asyncio.gather(*(_inspect_one(acc) for acc in accounts))
    return web.json_response(
        {
            "ok": True,
            "active_account_id": state.active_account_id,
            "accounts": list(matrix),
        }
    )


async def handle_create_account(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    try:
        data = await request.json()
    except Exception:
        return _json_error("Invalid JSON body")

    name = (data.get("name") or "").strip()
    region = (data.get("region") or state.default_region).strip().lower()
    raw_cookie = (data.get("raw") or "").strip()
    receiving_address = (data.get("receiving_address") or "").strip()
    start_capture = bool(data.get("capture", False))

    if not name:
        return _json_error("Vui lòng nhập tên gợi nhớ cho tài khoản")
    if region not in ("global", "china"):
        return _json_error('Region phải là "global" hoặc "china"')

    extras = state._load_extra_accounts()
    existing_ids = {"default", *(a["id"] for a in extras)}
    base_id = _slugify_account_id(name)
    acc_id = base_id
    suffix = 2
    while acc_id in existing_ids:
        acc_id = f"{base_id}-{suffix}"
        suffix += 1

    state.accounts_dir.mkdir(parents=True, exist_ok=True)
    cookie_path = state.accounts_dir / f"{acc_id}.txt"
    apple_id = ""

    if raw_cookie:
        cookie_path.write_text(raw_cookie + "\n", encoding="utf-8")
        try:
            load_cookie_context(str(cookie_path), region)
            account_raw = await fetch_account_info(str(cookie_path), region)
        except Exception as exc:
            cookie_path.unlink(missing_ok=True)
            return _json_error(f"Không đọc được cookie: {exc}")
        if "error" in account_raw:
            cookie_path.unlink(missing_ok=True)
            return _json_error(f"Cookie không hợp lệ: {account_raw['error']}")
        apple_id = account_summary(account_raw).get("apple_id") or ""

    new_acc = {
        "id": acc_id,
        "name": name,
        "cookie_file": str(cookie_path),
        "region": region,
        "apple_id": apple_id,
        "receiving_address": receiving_address,
    }
    extras.append(new_acc)
    state._save_extra_accounts(extras)
    state.switch_account(acc_id)
    if raw_cookie:
        await _refresh_account(state, force=True)

    capture_started = False
    if start_capture and not raw_cookie:
        profile_dir = str(Path(state.default_cookie_file).resolve().parent / f".cookie-browser-profile-{acc_id}")

        async def _capture_new():
            state.capture_last_result = None
            try:
                ok = await _capture_cookie(str(cookie_path), region, profile_dir_path=profile_dir)
                if ok:
                    await _refresh_account(state, force=True)
                    if state.cached_account:
                        cur = state._load_extra_accounts()
                        for item in cur:
                            if item["id"] == acc_id:
                                item["apple_id"] = state.cached_account.get("apple_id") or ""
                        state._save_extra_accounts(cur)
                    state.capture_last_result = {
                        "ok": True,
                        "message": f'Đã bắt cookie cho "{name}" thành công',
                    }
                else:
                    state.capture_last_result = {
                        "ok": False,
                        "message": f'Không bắt được cookie cho "{name}"',
                    }
            except Exception as exc:
                state.capture_last_result = {"ok": False, "message": str(exc)}

        state.capture_task = asyncio.create_task(_capture_new())
        capture_started = True

    return web.json_response(
        {
            "ok": True,
            "account": {
                "id": acc_id,
                "name": name,
                "region": region,
                "apple_id": apple_id,
                "has_cookie": cookie_path.exists() and cookie_path.stat().st_size > 0,
                "is_active": True,
                "is_default": False,
            },
            "capture_started": capture_started,
        }
    )


async def handle_switch_account(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    try:
        data = await request.json()
    except Exception:
        return _json_error("Invalid JSON body")

    account_id = (data.get("id") or "").strip()
    switched = state.switch_account(account_id)
    if switched is None:
        return _json_error("Không tìm thấy tài khoản", status=404)

    await _refresh_account(state, force=True)
    return web.json_response(
        {
            "ok": True,
            "active_account_id": state.active_account_id,
            "account": state.cached_account,
            "account_error": state.cached_account_error,
        }
    )


async def handle_delete_account(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    account_id = request.match_info["account_id"].strip()
    if account_id == "default":
        return _json_error("Không thể xóa tài khoản chính mặc định", status=400)

    extras = state._load_extra_accounts()
    kept = []
    removed = None
    for acc in extras:
        if acc["id"] == account_id:
            removed = acc
        else:
            kept.append(acc)

    if removed is None:
        return _json_error("Không tìm thấy tài khoản", status=404)

    state._save_extra_accounts(kept)
    Path(removed["cookie_file"]).unlink(missing_ok=True)

    if state.active_account_id == account_id:
        state.switch_account("default")
        await _refresh_account(state, force=True)

    return web.json_response(
        {"ok": True, "deleted": account_id, "active_account_id": state.active_account_id}
    )


async def handle_save_cookie(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    try:
        data = await request.json()
    except Exception:
        return _json_error("Invalid JSON body")

    raw = (data.get("raw") or "").strip()
    region = (data.get("region") or state.region).strip().lower()
    if region not in ("global", "china"):
        return _json_error('Region phải là "global" hoặc "china"')
    if not raw:
        return _json_error("Vui lòng dán nội dung Cookie hoặc Copy as cURL")

    cookie_path = Path(state.cookie_file)
    backup_path = cookie_path.with_name(f"{cookie_path.name}.bak")
    had_existing = cookie_path.exists() and cookie_path.stat().st_size > 0
    if had_existing:
        shutil.copy2(cookie_path, backup_path)

    cookie_path.write_text(raw + "\n", encoding="utf-8")
    try:
        load_cookie_context(state.cookie_file, region)
        account_raw = await fetch_account_info(state.cookie_file, region)
    except Exception as exc:
        if had_existing and backup_path.exists():
            shutil.copy2(backup_path, cookie_path)
        return _json_error(f"Không đọc được cookie: {exc}")

    if "error" in account_raw:
        if had_existing and backup_path.exists():
            shutil.copy2(backup_path, cookie_path)
        return _json_error(f"Cookie không hợp lệ: {account_raw['error']}")

    state.region = region
    state.cached_account = account_summary(account_raw)
    state.cached_account_error = None
    return web.json_response({"ok": True, "region": region, "account": state.cached_account})


async def handle_capture_cookie(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    if state.capture_task and not state.capture_task.done():
        return web.json_response({"ok": True, "running": True, "message": "Đang mở trình duyệt bắt cookie..."})

    try:
        data = await request.json()
    except Exception:
        data = {}

    region = (data.get("region") or state.region).strip().lower()
    if region in ("global", "china"):
        state.region = region

    async def _runner():
        state.capture_last_result = None
        profile_dir = (
            None
            if state.active_account_id == "default"
            else str(
                Path(state.default_cookie_file).resolve().parent
                / f".cookie-browser-profile-{state.active_account_id}"
            )
        )
        try:
            ok = await _capture_cookie(
                state.cookie_file, state.region, profile_dir_path=profile_dir
            )
            if ok:
                await _refresh_account(state, force=True)
                state.capture_last_result = {
                    "ok": True,
                    "message": "Đã bắt và lưu cookie thành công",
                }
            else:
                state.capture_last_result = {
                    "ok": False,
                    "message": "Không bắt được cookie (hết thời gian hoặc bị hủy)",
                }
        except Exception as exc:
            state.capture_last_result = {"ok": False, "message": str(exc)}

    state.capture_task = asyncio.create_task(_runner())
    return web.json_response(
        {
            "ok": True,
            "running": True,
            "message": "Đã mở trình duyệt, vui lòng đăng nhập iCloud và bấm vào Hide My Email.",
        }
    )


async def handle_list_addresses(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    filter_state = request.query.get("state") or None
    if filter_state == "all":
        filter_state = None
    if filter_state and filter_state not in ADDRESS_STATES:
        return _json_error(f"Trạng thái không hợp lệ: {filter_state}")

    active_param = (request.query.get("active") or "all").lower()
    active_filter: Optional[bool]
    if active_param == "true":
        active_filter = True
    elif active_param == "false":
        active_filter = False
    else:
        active_filter = None

    query = (request.query.get("q") or "").strip() or None
    batch_id = (request.query.get("batch_id") or "").strip() or None
    account_id = (request.query.get("account_id") or "").strip() or None
    if account_id == "all":
        account_id = None
    try:
        limit = max(1, min(2000, int(request.query.get("limit", "100"))))
    except ValueError:
        limit = 100
    try:
        offset = max(0, int(request.query.get("offset", "0")))
    except ValueError:
        offset = 0

    name_map = state.account_name_map()
    conn = state.db()
    try:
        total_filtered = count_addresses(
            conn,
            state=filter_state,
            active=active_filter,
            query=query,
            batch_id=batch_id,
            account_id=account_id,
        )
        rows = list_addresses(
            conn,
            state=filter_state,
            limit=limit,
            active=active_filter,
            query=query,
            batch_id=batch_id,
            offset=offset,
            account_id=account_id,
        )
        counts = _db_counts(conn)
        mail_rows = conn.execute(
            """
            SELECT LOWER(hme_address) AS addr,
                   COUNT(*) AS total,
                   SUM(CASE WHEN is_read = 0 THEN 1 ELSE 0 END) AS unread
            FROM messages
            WHERE hme_address IS NOT NULL AND hme_address != ''
            GROUP BY LOWER(hme_address)
            """
        ).fetchall()
        mail_map = {
            r["addr"]: (int(r["total"]), int(r["unread"] or 0)) for r in mail_rows
        }
        items = []
        for row in rows:
            item = _address_payload(row)
            owner_id = (row["account_id"] or "default") if "account_id" in row.keys() else "default"
            item["account_id"] = owner_id
            item["account_name"] = name_map.get(owner_id, owner_id)
            total_m, unread_m = mail_map.get(item["email"].lower(), (0, 0))
            item["mail_count"] = total_m
            item["unread_mail_count"] = unread_m
            items.append(item)
    finally:
        conn.close()

    return web.json_response(
        {
            "ok": True,
            "addresses": items,
            "counts": counts,
            "total_filtered": total_filtered,
            "limit": limit,
            "offset": offset,
        }
    )


async def handle_pick_unused_address(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    try:
        data = await request.json()
    except Exception:
        data = {}

    mark_used = bool(data.get("mark_used", True))
    query = (data.get("q") or "").strip() or None

    conn = state.db()
    try:
        rows = list_addresses(conn, state="unused", limit=1, active=True, query=query)
        if not rows:
            return web.json_response(
                {
                    "ok": True,
                    "found": False,
                    "email": None,
                    "counts": _db_counts(conn),
                }
            )
        chosen = rows[0]
        email = chosen["email"]
        if mark_used:
            mark_address(conn, email, "used")
            chosen = conn.execute(
                f"SELECT {ADDRESS_COLUMNS} FROM addresses WHERE email = ?", (email,)
            ).fetchone()
        counts = _db_counts(conn)
        payload = _address_payload(chosen) if chosen else {"email": email}
    finally:
        conn.close()

    return web.json_response(
        {"ok": True, "found": True, "email": email, "address": payload, "counts": counts}
    )


async def handle_bulk_addresses(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    try:
        data = await request.json()
    except Exception:
        return _json_error("Invalid JSON body")

    emails = [str(e).strip() for e in (data.get("emails") or []) if str(e).strip()]
    action = (data.get("action") or "").strip()
    if not emails:
        return _json_error("Chưa chọn địa chỉ nào")

    updated = 0
    failed: list[dict[str, str]] = []

    if action == "mark_state":
        new_state = data.get("state")
        if new_state not in ADDRESS_STATES:
            return _json_error(f"Trạng thái không hợp lệ: {new_state}")
        conn = state.db()
        try:
            for email in emails:
                mark_address(conn, email, new_state)
                updated += 1
            counts = _db_counts(conn)
        finally:
            conn.close()
        return web.json_response(
            {"ok": True, "updated": updated, "failed": failed, "counts": counts}
        )

    if action in ("set_active", "delete_icloud"):
        target_active = bool(data.get("is_active"))
        # Group emails by owning account_id so each email hits its own iCloud account!
        conn = state.db()
        try:
            grouped: dict[str, list[str]] = {}
            for email in emails:
                owner_id = _address_owner_id(conn, email, fallback=state.active_account_id)
                grouped.setdefault(owner_id, []).append(email)
        finally:
            conn.close()

        for owner_id, owner_emails in grouped.items():
            acc = state.get_account(owner_id)
            if not acc["has_cookie"]:
                for email in owner_emails:
                    failed.append({"email": email, "error": f'Tài khoản "{acc["name"]}" chưa có cookie'})
                continue
            async with RichHideMyEmail(
                cookie_file=acc["cookie_file"], no_output_file=True, region=acc["region"]
            ) as client:
                for email in owner_emails:
                    if action == "set_active":
                        res = await client.set_active(email, target_active)
                        if res.get("ok"):
                            conn = state.db()
                            try:
                                set_address_metadata(conn, email, is_active=target_active)
                            finally:
                                conn.close()
                            updated += 1
                        else:
                            err = res.get("error") or {}
                            failed.append({"email": email, "error": err.get("message") or "Failed"})
                    else:
                        res = await client.delete_address(email)
                        if res.get("ok"):
                            conn = state.db()
                            try:
                                delete_local_address(conn, email)
                            finally:
                                conn.close()
                            updated += 1
                        else:
                            err = res.get("error") or {}
                            failed.append({"email": email, "error": err.get("message") or "Failed"})

        conn = state.db()
        try:
            counts = _db_counts(conn)
        finally:
            conn.close()
        return web.json_response(
            {"ok": True, "updated": updated, "failed": failed, "counts": counts}
        )

    return _json_error(f"Hành động bulk không hỗ trợ: {action}")


async def handle_delete_address(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    email = request.match_info["email"].strip()
    if not email:
        return _json_error("Thiếu địa chỉ email")

    local_only = request.query.get("local_only") in ("1", "true", "yes")
    if not local_only:
        conn = state.db()
        try:
            owner_id = _address_owner_id(conn, email, fallback=state.active_account_id)
        finally:
            conn.close()
        acc = state.get_account(owner_id)
        if not acc["has_cookie"]:
            return _json_error(f'Tài khoản "{acc["name"]}" chưa có cookie để xóa trên iCloud')
        async with RichHideMyEmail(
            cookie_file=acc["cookie_file"], no_output_file=True, region=acc["region"]
        ) as client:
            res = await client.delete_address(email)
            if not res.get("ok"):
                err = res.get("error") or {}
                return _json_error(
                    err.get("message") or "Không xóa được địa chỉ trên iCloud",
                    status=502,
                )

    conn = state.db()
    try:
        delete_local_address(conn, email)
        counts = _db_counts(conn)
    finally:
        conn.close()

    return web.json_response({"ok": True, "deleted": email, "counts": counts})


async def handle_sync_addresses(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    if not Path(state.cookie_file).exists():
        return _json_error("Chưa có file cookies.txt", status=400)

    async with RichHideMyEmail(
        cookie_file=state.cookie_file, no_output_file=True, region=state.region
    ) as client:
        res = await client.list_email()
        if not res or not res.get("success"):
            err = bridge_error(res)
            return _json_error(err["message"], status=502, code=err["code"])

    conn = state.db()
    synced = 0
    try:
        for row in res.get("result", {}).get("hmeEmails", []):
            email = row.get("hme")
            if not email:
                continue
            upsert_address(
                conn,
                email=email,
                label=row.get("label") or "",
                state="unused",
                source="icloud",
                note=row.get("note") or "",
                is_active=bool(row.get("isActive", True)),
                created_at=_icloud_timestamp(row.get("createTimestamp")),
                account_id=state.active_account_id,
            )
            synced += 1
        counts = _db_counts(conn)
    finally:
        conn.close()

    return web.json_response({"ok": True, "synced": synced, "counts": counts})


async def handle_get_forward_to(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    if not Path(state.cookie_file).exists():
        return _json_error("Chưa có file cookies.txt", status=400)

    async with RichHideMyEmail(
        cookie_file=state.cookie_file, no_output_file=True, region=state.region
    ) as client:
        res = await client.list_email()
        if not res or not res.get("success"):
            err = bridge_error(res)
            return _json_error(err["message"], status=502, code=err["code"])

    result = res.get("result") or {}
    return web.json_response(
        {
            "ok": True,
            "selected": result.get("selectedForwardTo") or "",
            "options": result.get("forwardToEmails") or [],
        }
    )


async def handle_set_forward_to(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    if not Path(state.cookie_file).exists():
        return _json_error("Chưa có file cookies.txt", status=400)

    try:
        data = await request.json()
    except Exception:
        return _json_error("Invalid JSON body")

    email = (data.get("email") or "").strip()
    if not email:
        return _json_error("Vui lòng chọn địa chỉ chuyển tiếp")

    async with RichHideMyEmail(
        cookie_file=state.cookie_file, no_output_file=True, region=state.region
    ) as client:
        res = await client.update_forward_to(email)
        if not res or not res.get("success"):
            err = bridge_error(res)
            return _json_error(err["message"], status=502, code=err["code"])

    return web.json_response({"ok": True, "selected": email})


async def _generate_and_reserve_one(
    client: HideMyEmail, label: str, note: str
) -> tuple[Optional[str], Optional[dict]]:
    gen_res = await client.generate_email()
    if not gen_res or not gen_res.get("success"):
        return None, bridge_error(gen_res)

    email = gen_res.get("result", {}).get("hme")
    if not email:
        return None, {"code": None, "message": "iCloud không trả về địa chỉ email", "retry_after": None}

    reserve_res = await client.reserve_email(email, label, note)
    if not reserve_res or not reserve_res.get("success"):
        return None, bridge_error(reserve_res)

    return email, None


def _persist_generated_email(
    state: WebServerState,
    email: str,
    label: str,
    note: str,
    save_file: bool = True,
    batch_id: Optional[str] = None,
    account_id: Optional[str] = None,
) -> None:
    if save_file and state.output_file:
        with open(state.output_file, "a+", encoding="utf-8") as f:
            f.write(email + os.linesep)

    conn = state.db()
    try:
        upsert_address(
            conn,
            email=email,
            label=label,
            state="unused",
            source="web",
            note=note,
            is_active=True,
            batch_id=batch_id,
            account_id=account_id or state.active_account_id,
        )
    finally:
        conn.close()


async def handle_generate(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    if not Path(state.cookie_file).exists():
        return _json_error("Chưa có file cookies.txt", status=400)

    try:
        data = await request.json()
    except Exception:
        return _json_error("Invalid JSON body")

    label = (data.get("label") or "").strip()
    if not label:
        return _json_error("Vui lòng nhập Label cho email")

    note = (data.get("note") or DEFAULT_HME_NOTE).strip()
    save_file = bool(data.get("save_file", True))
    try:
        count = int(data.get("count", 1))
    except (TypeError, ValueError):
        return _json_error("Số lượng không hợp lệ")
    if count < 1 or count > 20:
        return _json_error("Tạo nhanh hỗ trợ từ 1 đến 20 email mỗi lần (nhiều hơn hãy dùng Batch Scheduler)")

    cookies, maildomain_host = load_cookie_context(state.cookie_file, state.region)
    if not cookies:
        return _json_error("File cookies.txt đang rỗng")

    created: list[str] = []
    created_items: list[dict[str, str]] = []
    last_error: Optional[dict] = None
    async with HideMyEmail(
        cookies=cookies, region=state.region, maildomain_host=maildomain_host
    ) as client:
        for _ in range(count):
            email, err = await _generate_and_reserve_one(client, label, note)
            if err:
                last_error = err
                break
            if email:
                created_at = utc_now()
                _persist_generated_email(state, email, label, note, save_file=save_file)
                created.append(email)
                created_items.append({"email": email, "created_at": created_at})

    conn = state.db()
    try:
        counts = _db_counts(conn)
        quota = _quota_info(conn, account_id=state.active_account_id)
    finally:
        conn.close()

    ok = len(created) == count
    return web.json_response(
        {
            "ok": ok,
            "emails": created,
            "items": created_items,
            "requested": count,
            "error": last_error["message"] if last_error else None,
            "error_detail": last_error,
            "counts": counts,
            "quota": quota,
        },
        status=200 if created or ok else 502,
    )


async def handle_patch_address(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    email = request.match_info["email"].strip()
    if not email:
        return _json_error("Thiếu địa chỉ email")

    try:
        data = await request.json()
    except Exception:
        return _json_error("Invalid JSON body")

    new_state = data.get("state")
    has_label = "label" in data
    has_note = "note" in data
    has_active = "is_active" in data

    if new_state is not None and new_state not in ADDRESS_STATES:
        return _json_error(f"Trạng thái không hợp lệ: {new_state}")

    # 1. Local state update
    if new_state is not None:
        conn = state.db()
        try:
            mark_address(conn, email, new_state)
        finally:
            conn.close()

    # 2. Remote iCloud updates (metadata / active) routed to owning account
    if has_label or has_note or has_active:
        conn = state.db()
        try:
            owner_id = _address_owner_id(conn, email, fallback=state.active_account_id)
        finally:
            conn.close()
        acc = state.get_account(owner_id)
        if not acc["has_cookie"]:
            return _json_error(f'Tài khoản "{acc["name"]}" chưa có cookie để cập nhật lên iCloud')

        async with RichHideMyEmail(
            cookie_file=acc["cookie_file"], no_output_file=True, region=acc["region"]
        ) as client:
            if has_label or has_note:
                meta_res = await client.update_metadata(
                    email,
                    label=data.get("label") if has_label else None,
                    note=data.get("note") if has_note else None,
                )
                if not meta_res.get("ok"):
                    err = meta_res.get("error") or {}
                    return _json_error(
                        err.get("message") or "Không cập nhật được metadata trên iCloud",
                        status=502,
                    )
                conn = state.db()
                try:
                    set_address_metadata(
                        conn, email, label=meta_res.get("label"), note=meta_res.get("note")
                    )
                finally:
                    conn.close()

            if has_active:
                active_res = await client.set_active(email, bool(data["is_active"]))
                if not active_res.get("ok"):
                    err = active_res.get("error") or {}
                    return _json_error(
                        err.get("message") or "Không đổi được trạng thái chuyển tiếp trên iCloud",
                        status=502,
                    )
                conn = state.db()
                try:
                    set_address_metadata(conn, email, is_active=bool(data["is_active"]))
                finally:
                    conn.close()

    conn = state.db()
    try:
        row = conn.execute(
            f"SELECT {ADDRESS_COLUMNS} FROM addresses WHERE email = ?", (email,)
        ).fetchone()
        counts = _db_counts(conn)
    finally:
        conn.close()

    return web.json_response(
        {
            "ok": True,
            "address": _address_payload(row) if row else {"email": email},
            "counts": counts,
        }
    )


def _is_rate_limit_error(err: Optional[dict]) -> bool:
    if not err:
        return False
    code = str(err.get("code") or "")
    msg = str(err.get("message") or "").lower()
    return (
        code in RATE_LIMIT_ERROR_CODES
        or "-41015" in msg
        or "rate limit" in msg
        or "too many" in msg
        or "limit" in msg and "30" in msg
    )


def _is_auth_error(err: Optional[dict]) -> bool:
    if not err:
        return False
    code = str(err.get("code") or "")
    msg = str(err.get("message") or "").lower()
    return (
        code in {"421", "401"}
        or "x-apple-webauth" in msg
        or "unauthorized" in msg
        or "authentication" in msg
        or "invalid cookie" in msg
    )


def _format_batch_label(template: str, index: int) -> str:
    if "{n}" in template:
        return template.replace("{n}", str(index))
    return template


def _latest_address_created_at(
    conn, account_id: Optional[str] = None
) -> Optional[datetime.datetime]:
    if account_id:
        row = conn.execute(
            "SELECT MAX(created_at) AS latest FROM addresses "
            "WHERE created_at IS NOT NULL AND created_at != '' AND account_id = ?",
            (account_id,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT MAX(created_at) AS latest FROM addresses "
            "WHERE created_at IS NOT NULL AND created_at != ''"
        ).fetchone()
    if not row or not row["latest"]:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(row["latest"]))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except ValueError:
        return None


def _compute_rate_limit_wait(
    conn,
    consecutive_rate_limits: int,
    retry_after: int = 0,
    now: Optional[datetime.datetime] = None,
    account_id: Optional[str] = None,
) -> tuple[int, str]:
    """Calculates dynamic cooldown = 1h (+2m buffer) after the most recent created email."""
    now_utc = now or datetime.datetime.now(datetime.timezone.utc)
    if consecutive_rate_limits > 1:
        wait = max(retry_after, RETRY_COOLDOWN_SECONDS)
        mins = max(1, round(wait / 60))
        return wait, f"Gặp rate-limit liên tiếp, thử lại sau {mins} phút..."

    latest = _latest_address_created_at(conn, account_id=account_id)
    if latest is not None:
        target_time = latest + datetime.timedelta(
            seconds=RATE_LIMIT_WINDOW_SECONDS + COOLDOWN_BUFFER_SECONDS
        )
        remaining = int((target_time - now_utc).total_seconds())
        if remaining > 0:
            wait = min(DEFAULT_COOLDOWN_SECONDS, max(retry_after, remaining))
            mins = max(1, round(wait / 60))
            latest_local = latest.astimezone().strftime("%H:%M:%S")
            return (
                wait,
                f"Gặp rate-limit Apple — nghỉ {mins} phút (1h sau mail gần nhất lúc {latest_local})...",
            )
        # Latest local email is already older than 1h+2m (e.g. external creation) -> short retry
        wait = max(retry_after, RETRY_COOLDOWN_SECONDS)
        mins = max(1, round(wait / 60))
        return wait, f"Gặp rate-limit Apple — thử lại sau {mins} phút..."

    wait = max(retry_after, DEFAULT_COOLDOWN_SECONDS)
    mins = max(1, round(wait / 60))
    return wait, f"Gặp rate-limit Apple — nghỉ {mins} phút rồi tự chạy lại..."


async def _sleep_until_responsive(
    state: WebServerState, batch_id: str, until: datetime.datetime
) -> bool:
    """Sleeps until `until` in 2s slices. Returns False if batch was stopped/deleted."""
    while datetime.datetime.now(datetime.timezone.utc) < until:
        conn = state.db()
        try:
            current = get_batch(conn, batch_id)
        finally:
            conn.close()
        if current is None or current["state"] == "stopped":
            return False
        await asyncio.sleep(2)
    return True


async def _run_batch_worker(state: WebServerState, batch_id: str) -> None:
    runtime = state.batch_runtimes.setdefault(batch_id, BatchRuntime())
    runtime.last_error = None
    runtime.cooldown_until = None
    runtime.auth_expired = False
    runtime.status_message = "Đang chạy..."
    account_cooldowns: dict[str, datetime.datetime] = {}
    account_consecutive: dict[str, int] = {}
    rr_index = 0

    try:
        while True:
            conn = state.db()
            try:
                row = get_batch(conn, batch_id)
            finally:
                conn.close()

            if row is None:
                runtime.status_message = "Không tìm thấy batch"
                return

            if row["state"] == "stopped":
                runtime.status_message = "Đã dừng"
                runtime.cooldown_until = None
                return

            if int(row["reserved"]) >= int(row["target"]):
                conn = state.db()
                try:
                    set_batch_state(conn, batch_id, "finished")
                finally:
                    conn.close()
                runtime.status_message = "Hoàn thành"
                runtime.cooldown_until = None
                return

            if row["state"] == "paused":
                runtime.status_message = "Đang tạm dừng"
                await asyncio.sleep(2)
                continue

            batch_account_id = (
                (row["account_id"] or "default")
                if "account_id" in row.keys()
                else "default"
            )
            is_auto_pool = batch_account_id == "auto"

            if is_auto_pool:
                candidates = [a for a in state.list_accounts() if a["has_cookie"]]
            else:
                acc = state.get_account(batch_account_id)
                candidates = [acc] if acc["has_cookie"] else []

            if not candidates:
                runtime.last_error = "Chưa có tài khoản nào có Cookie hợp lệ"
                runtime.auth_expired = True
                runtime.status_message = "Tạm dừng do thiếu cookie"
                conn = state.db()
                try:
                    set_batch_state(conn, batch_id, "paused")
                finally:
                    conn.close()
                continue

            now_utc = datetime.datetime.now(datetime.timezone.utc)
            chosen_acc = None
            for offset in range(len(candidates)):
                idx = (rr_index + offset) % len(candidates)
                cand = candidates[idx]
                cd_until = account_cooldowns.get(cand["id"])
                if cd_until is None or cd_until <= now_utc:
                    chosen_acc = cand
                    rr_index = idx
                    break

            if chosen_acc is None:
                earliest_id, earliest_until = min(
                    (
                        (c["id"], account_cooldowns[c["id"]])
                        for c in candidates
                        if c["id"] in account_cooldowns
                    ),
                    key=lambda item: item[1],
                )
                earliest_name = state.account_name_map().get(earliest_id, earliest_id)
                runtime.cooldown_until = earliest_until.isoformat()
                runtime.status_message = (
                    f"Tất cả tài khoản đang cooldown — chờ {earliest_name} mở sớm nhất..."
                )
                keep_going = await _sleep_until_responsive(state, batch_id, earliest_until)
                runtime.cooldown_until = None
                if not keep_going:
                    runtime.status_message = "Đã dừng"
                    return
                continue

            aid = chosen_acc["id"]
            aname = chosen_acc["name"]
            next_label = _format_batch_label(row["label"], int(row["reserved"]) + 1)
            batch_note = (
                (row["note"] or DEFAULT_HME_NOTE)
                if "note" in row.keys()
                else DEFAULT_HME_NOTE
            )

            cookies, maildomain_host = load_cookie_context(
                chosen_acc["cookie_file"], chosen_acc["region"]
            )
            async with HideMyEmail(
                cookies=cookies,
                region=chosen_acc["region"],
                maildomain_host=maildomain_host,
            ) as client:
                email, err = await _generate_and_reserve_one(
                    client, next_label, batch_note
                )

            if email:
                account_consecutive[aid] = 0
                account_cooldowns.pop(aid, None)
                runtime.auth_expired = False
                _persist_generated_email(
                    state,
                    email=email,
                    label=next_label,
                    note=batch_note,
                    save_file=True,
                    batch_id=batch_id,
                    account_id=aid,
                )
                runtime.last_error = None
                runtime.cooldown_until = None
                runtime.status_message = (
                    f"[{aname}] Vừa tạo {email}" if is_auto_pool else f"Vừa tạo {email}"
                )
                interval = max(1, int(row["interval_seconds"] or 5))
                await asyncio.sleep(interval)
                continue

            if _is_rate_limit_error(err):
                account_consecutive[aid] = account_consecutive.get(aid, 0) + 1
                retry_after = int((err or {}).get("retry_after") or 0)
                conn = state.db()
                try:
                    wait_seconds, status_msg = _compute_rate_limit_wait(
                        conn,
                        consecutive_rate_limits=account_consecutive[aid],
                        retry_after=retry_after,
                        account_id=aid,
                    )
                finally:
                    conn.close()
                until = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
                    seconds=wait_seconds
                )
                account_cooldowns[aid] = until
                runtime.last_error = (err or {}).get("message")

                if is_auto_pool and len(candidates) > 1:
                    rr_index = (rr_index + 1) % len(candidates)
                    runtime.status_message = (
                        f"[{aname}] dính limit → đang chuyển sang tài khoản kế tiếp..."
                    )
                    await asyncio.sleep(1)
                    continue

                runtime.cooldown_until = until.isoformat()
                runtime.status_message = status_msg
                keep_going = await _sleep_until_responsive(state, batch_id, until)
                runtime.cooldown_until = None
                if not keep_going:
                    runtime.status_message = "Đã dừng"
                    return
                continue

            runtime.last_error = (err or {}).get("message") or "Lỗi không xác định"
            runtime.auth_expired = _is_auth_error(err)
            if runtime.auth_expired:
                runtime.status_message = (
                    f'Cookie của "{aname}" đã hết hạn! Hãy bắt lại Cookie rồi bấm Tiếp tục.'
                )
            else:
                runtime.status_message = f"[{aname}] Lỗi: {runtime.last_error} (đã tạm dừng)"
            conn = state.db()
            try:
                set_batch_state(conn, batch_id, "paused")
            finally:
                conn.close()
    except asyncio.CancelledError:
        runtime.status_message = "Đã hủy worker"
        raise


def _enrich_batch(state: WebServerState, row) -> dict[str, Any]:
    payload = _batch_payload(row)
    payload["note"] = (row["note"] or "") if "note" in row.keys() else ""
    batch_acc_id = (
        (row["account_id"] or "default") if "account_id" in row.keys() else "default"
    )
    payload["account_id"] = batch_acc_id
    payload["account_name"] = (
        "Tất cả (Auto-Rotate)"
        if batch_acc_id == "auto"
        else state.account_name_map().get(batch_acc_id, batch_acc_id)
    )
    runtime = state.batch_runtimes.get(row["id"])
    payload["worker_active"] = bool(runtime and runtime.task and not runtime.task.done())
    payload["status_message"] = runtime.status_message if runtime else ""
    payload["cooldown_until"] = runtime.cooldown_until if runtime else None
    payload["last_error"] = runtime.last_error if runtime else None
    payload["auth_expired"] = bool(runtime.auth_expired) if runtime else False
    return payload


async def handle_list_batches(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    conn = state.db()
    try:
        rows = list_batches(conn, limit=50)
        items = [_enrich_batch(state, row) for row in rows]
    finally:
        conn.close()
    return web.json_response({"ok": True, "batches": items})


async def handle_create_batch(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    try:
        data = await request.json()
    except Exception:
        return _json_error("Invalid JSON body")

    label = (data.get("label") or "").strip()
    note = (data.get("note") or "").strip()
    account_id = (data.get("account_id") or state.active_account_id or "default").strip()
    if not label:
        return _json_error("Vui lòng nhập Label cho batch")

    try:
        target = int(data.get("target", 5))
        interval_seconds = int(data.get("interval_seconds", 5))
    except (TypeError, ValueError):
        return _json_error("target hoặc interval_seconds không hợp lệ")

    if target < 1 or target > 500:
        return _json_error("Mục tiêu batch phải từ 1 đến 500")
    if interval_seconds < 1 or interval_seconds > 3600:
        return _json_error("Khoảng nghỉ phải từ 1 đến 3600 giây")

    conn = state.db()
    try:
        row = create_batch(
            conn,
            label=label,
            target=target,
            interval_seconds=interval_seconds,
            note=note,
            account_id=account_id,
        )
    finally:
        conn.close()

    runtime = BatchRuntime()
    state.batch_runtimes[row["id"]] = runtime
    runtime.task = asyncio.create_task(_run_batch_worker(state, row["id"]))

    return web.json_response({"ok": True, "batch": _enrich_batch(state, row)})


async def handle_resume_all_batches(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    conn = state.db()
    resumed = 0
    try:
        rows = list_batches(conn, limit=50)
        for row in rows:
            if row["state"] in ("running", "paused") and int(row["reserved"]) < int(row["target"]):
                runtime = state.batch_runtimes.get(row["id"])
                if runtime is None or runtime.task is None or runtime.task.done():
                    set_batch_state(conn, row["id"], "running")
                    rt = BatchRuntime()
                    state.batch_runtimes[row["id"]] = rt
                    rt.task = asyncio.create_task(_run_batch_worker(state, row["id"]))
                    resumed += 1
    finally:
        conn.close()
    return web.json_response({"ok": True, "resumed": resumed})


async def handle_batch_action(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    batch_id = request.match_info["batch_id"]
    action = request.match_info["action"]

    target_state_map = {
        "pause": "paused",
        "resume": "running",
        "stop": "stopped",
    }
    if action not in target_state_map:
        return _json_error(f"Hành động không hỗ trợ: {action}")

    conn = state.db()
    try:
        row = set_batch_state(conn, batch_id, target_state_map[action])
    finally:
        conn.close()

    if row is None:
        return _json_error("Không tìm thấy batch", status=404)

    runtime = state.batch_runtimes.get(batch_id)
    if action == "resume":
        if runtime is None or runtime.task is None or runtime.task.done():
            runtime = BatchRuntime()
            state.batch_runtimes[batch_id] = runtime
            runtime.task = asyncio.create_task(_run_batch_worker(state, batch_id))
    elif action == "stop" and runtime and runtime.task and not runtime.task.done():
        runtime.task.cancel()
        runtime.cooldown_until = None
        runtime.status_message = "Đã dừng"

    return web.json_response({"ok": True, "batch": _enrich_batch(state, row)})


async def handle_delete_batch(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    batch_id = request.match_info["batch_id"]
    runtime = state.batch_runtimes.pop(batch_id, None)
    if runtime and runtime.task and not runtime.task.done():
        runtime.task.cancel()

    conn = state.db()
    try:
        deleted = delete_batch(conn, batch_id)
    finally:
        conn.close()

    if not deleted:
        return _json_error("Không tìm thấy batch", status=404)
    return web.json_response({"ok": True, "deleted": batch_id})


async def handle_get_inbox_config(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    raw = _read_raw_inbox_config(state.inbox_config_file)
    if not raw:
        return web.json_response({"ok": True, "configured": False, "provider": None, "config": None})

    provider = raw.get("provider") or ("imap" if raw.get("host") else "imap")
    if provider == "cloudflare_worker":
        return web.json_response(
            {
                "ok": True,
                "configured": bool(raw.get("worker_url")),
                "provider": "cloudflare_worker",
                "config": {
                    "provider": "cloudflare_worker",
                    "worker_url": raw.get("worker_url") or "",
                    "receiving_address": raw.get("receiving_address") or "",
                    "has_token": bool(raw.get("worker_token")),
                },
            }
        )

    try:
        cfg = load_config(state.inbox_config_file)
    except Exception as exc:
        return _json_error(f"Không đọc được cấu hình inbox: {exc}", status=500)

    return web.json_response(
        {
            "ok": True,
            "configured": True,
            "provider": "imap",
            "config": {
                "provider": "imap",
                "host": cfg.host,
                "port": cfg.port,
                "username": cfg.username,
                "masked_account": mask_account(cfg.username),
                "folder": cfg.folder,
                "use_ssl": cfg.use_ssl,
                "has_password": bool(cfg.password),
            },
        }
    )


def _test_imap_connection(config: InboxConfig) -> None:
    mailbox = (
        imaplib.IMAP4_SSL(config.host, config.port)
        if config.use_ssl
        else imaplib.IMAP4(config.host, config.port)
    )
    try:
        mailbox.login(config.username, config.password)
        status, _ = mailbox.select(config.folder)
        if status != "OK":
            raise RuntimeError(f"Không mở được thư mục IMAP: {config.folder}")
    finally:
        try:
            mailbox.logout()
        except Exception:
            pass


async def _fetch_worker_json(worker_url: str, token: str, path: str) -> dict[str, Any]:
    url = worker_url.rstrip("/") + path
    connector = aiohttp.TCPConnector(
        ssl_context=ssl.create_default_context(cafile=certifi.where())
    )
    async with aiohttp.ClientSession(
        headers={"Authorization": f"Bearer {token}"},
        timeout=aiohttp.ClientTimeout(total=20),
        connector=connector,
    ) as session:
        async with session.get(url) as resp:
            data = await resp.json(content_type=None)
            if resp.status != 200 or not data.get("ok"):
                raise RuntimeError(data.get("error") or f"HTTP {resp.status}")
            return data


async def handle_save_inbox_config(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    try:
        data = await request.json()
    except Exception:
        return _json_error("Invalid JSON body")

    provider = (data.get("provider") or "imap").strip().lower()
    test_conn = bool(data.get("test", False))
    existing_raw = _read_raw_inbox_config(state.inbox_config_file) or {}

    if provider == "cloudflare_worker":
        worker_url = (data.get("worker_url") or "").strip().rstrip("/")
        worker_token = (data.get("worker_token") or "").strip()
        receiving_address = (data.get("receiving_address") or "").strip()
        if not worker_url:
            return _json_error("Vui lòng nhập Worker URL")
        if not worker_token and existing_raw.get("provider") == "cloudflare_worker":
            worker_token = (existing_raw.get("worker_token") or "").strip()
        if not worker_token:
            return _json_error("Vui lòng nhập Worker API Token")

        if test_conn:
            try:
                await _fetch_worker_json(worker_url, worker_token, "/latest")
            except Exception as exc:
                return _json_error(f"Kết nối Cloudflare Worker thất bại: {exc}", status=502)

        payload = {
            "provider": "cloudflare_worker",
            "worker_url": worker_url,
            "worker_token": worker_token,
            "receiving_address": receiving_address,
        }
        Path(state.inbox_config_file).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return web.json_response(
            {
                "ok": True,
                "configured": True,
                "provider": "cloudflare_worker",
                "masked_account": receiving_address or worker_url,
            }
        )

    host = (data.get("host") or "").strip()
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    folder = (data.get("folder") or DEFAULT_FOLDER).strip() or DEFAULT_FOLDER
    use_ssl = bool(data.get("use_ssl", True))
    try:
        port = int(data.get("port", 993 if use_ssl else 143))
    except (TypeError, ValueError):
        return _json_error("Port không hợp lệ")

    if not host or not username:
        return _json_error("Vui lòng nhập IMAP Host và Username")

    if not password and existing_raw.get("password"):
        password = existing_raw["password"]

    if not password:
        return _json_error("Vui lòng nhập mật khẩu (nên dùng App Password)")

    cfg = InboxConfig(
        host=host,
        port=port,
        username=username,
        password=password,
        folder=folder,
        use_ssl=use_ssl,
    )

    if test_conn:
        try:
            await asyncio.to_thread(_test_imap_connection, cfg)
        except Exception as exc:
            return _json_error(f"Kết nối IMAP thất bại: {exc}", status=502)

    save_config(cfg, state.inbox_config_file)
    return web.json_response(
        {
            "ok": True,
            "configured": True,
            "provider": "imap",
            "masked_account": mask_account(cfg.username),
        }
    )


async def handle_sync_inbox(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    if not Path(state.inbox_config_file).exists():
        return _json_error("Chưa cấu hình hộp thư nhận mail", status=400)

    try:
        data = await request.json()
    except Exception:
        data = {}

    try:
        limit = max(1, min(500, int(data.get("limit", 100))))
    except (TypeError, ValueError):
        limit = 100

    inserted, err = await _sync_imap_if_configured(state, limit=limit)
    if err:
        return _json_error(f"Đồng bộ hộp thư thất bại: {err}", status=502)

    conn = state.db()
    try:
        unread = count_unread(conn)
    finally:
        conn.close()

    return web.json_response(
        {
            "ok": True,
            "inserted": inserted,
            "unread_count": unread,
        }
    )


def _full_message_payload(row, include_body: bool = True) -> dict[str, Any]:
    payload = _message_payload(row)
    keys = row.keys()
    payload["recipients"] = row["recipients"] or "" if "recipients" in keys else ""
    payload["verify_url"] = row["verify_url"] or "" if "verify_url" in keys else ""
    if include_body:
        payload["body_text"] = (
            (row["body_text"] or row["body_preview"] or "")
            if "body_text" in keys
            else (row["body_preview"] or "")
        )
        payload["body_html"] = (row["body_html"] or "") if "body_html" in keys else ""
    return payload


async def _sync_imap_if_configured(state: WebServerState, limit: int = 100) -> tuple[int, Optional[str]]:
    raw = _read_raw_inbox_config(state.inbox_config_file)
    if not raw:
        return 0, "Chưa cấu hình nguồn nhận mail"

    provider = raw.get("provider") or ("imap" if raw.get("host") else "imap")
    if provider == "cloudflare_worker":
        worker_url = (raw.get("worker_url") or "").strip().rstrip("/")
        worker_token = (raw.get("worker_token") or "").strip()
        if not worker_url or not worker_token:
            return 0, "Thiếu Worker URL hoặc API Token"

        since_key = f"cf_since_id:{worker_url}"
        conn = state.db()
        try:
            since_id = int(get_setting(conn, since_key, "0") or "0")
        except ValueError:
            since_id = 0
        finally:
            conn.close()

        query_path = f"/messages?limit={limit}"
        if since_id > 0:
            query_path += f"&since_id={since_id}"
        try:
            data = await _fetch_worker_json(worker_url, worker_token, query_path)
        except Exception as exc:
            return 0, str(exc)

        account_key = f"cf-worker@{worker_url}"
        conn = state.db()
        inserted = 0
        max_id = since_id
        try:
            for item in data.get("messages") or []:
                raw_id = item.get("id")
                try:
                    if raw_id is not None and int(raw_id) > max_id:
                        max_id = int(raw_id)
                except (TypeError, ValueError):
                    pass
                uid = str(item.get("uid") or raw_id or "")
                if not uid:
                    continue
                record = {
                    "account_key": account_key,
                    "folder": "CLOUDFLARE",
                    "uid": uid,
                    "sender": item.get("sender") or "",
                    "recipients": item.get("recipients") or "",
                    "hme_address": item.get("hme_address") or "",
                    "subject": item.get("subject") or "",
                    "code": item.get("code") or "",
                    "verify_url": item.get("verify_url") or "",
                    "body_preview": item.get("body_preview") or "",
                    "body_text": item.get("body_text") or item.get("body_preview") or "",
                    "body_html": item.get("body_html") or "",
                    "received_at": item.get("received_at") or "",
                    "created_at": item.get("created_at") or utc_now(),
                }
                if insert_message(conn, record):
                    inserted += 1
            if max_id > since_id:
                set_setting(conn, since_key, str(max_id))
        finally:
            conn.close()
        return inserted, None

    try:
        cfg = load_config(state.inbox_config_file)
        inserted_list = await asyncio.to_thread(sync_inbox, cfg, state.db_file, limit)
        return len(inserted_list), None
    except Exception as exc:
        return 0, str(exc)


async def handle_list_messages(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    only_codes = request.query.get("only_codes") in ("1", "true", "yes")
    only_unread = request.query.get("only_unread") in ("1", "true", "yes")
    include_body = request.query.get("include_body") in ("1", "true", "yes")
    sync_first = request.query.get("sync") in ("1", "true", "yes")
    hme = (request.query.get("hme") or request.query.get("email") or "").strip() or None
    query = (request.query.get("q") or "").strip().lower()
    try:
        limit = max(1, min(500, int(request.query.get("limit", "100"))))
    except ValueError:
        limit = 100

    sync_error = None
    if sync_first:
        _, sync_error = await _sync_imap_if_configured(state, limit=limit)

    conn = state.db()
    try:
        rows = list_messages(
            conn,
            only_codes=only_codes,
            limit=limit,
            only_unread=only_unread,
            hme_address=hme,
        )
        items = [_full_message_payload(row, include_body=include_body) for row in rows]
        if query:
            items = [
                m
                for m in items
                if query in (m.get("hme_address") or "").lower()
                or query in (m.get("sender") or "").lower()
                or query in (m.get("subject") or "").lower()
                or query in (m.get("code") or "").lower()
                or query in (m.get("body_preview") or "").lower()
            ]
        unread = count_unread(conn)
    finally:
        conn.close()

    return web.json_response(
        {
            "ok": True,
            "messages": items,
            "unread_count": unread,
            "sync_error": sync_error,
        }
    )


async def handle_get_message(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    try:
        message_id = int(request.match_info["message_id"])
    except ValueError:
        return _json_error("ID tin nhắn không hợp lệ", status=400)

    mark_read = request.query.get("mark_read") in ("1", "true", "yes")
    conn = state.db()
    try:
        row = get_message(conn, message_id)
        if row is None:
            return _json_error("Không tìm thấy tin nhắn", status=404)
        if mark_read and not row["is_read"]:
            mark_messages_read(conn, [message_id])
            row = get_message(conn, message_id)
        payload = _full_message_payload(row, include_body=True)
        unread = count_unread(conn)
    finally:
        conn.close()

    return web.json_response({"ok": True, "message": payload, "unread_count": unread})


async def handle_delete_message(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    try:
        message_id = int(request.match_info["message_id"])
    except ValueError:
        return _json_error("ID tin nhắn không hợp lệ", status=400)

    conn = state.db()
    try:
        deleted = delete_message(conn, message_id)
        unread = count_unread(conn)
    finally:
        conn.close()

    if not deleted:
        return _json_error("Không tìm thấy tin nhắn", status=404)
    return web.json_response({"ok": True, "deleted": True, "unread_count": unread})


async def handle_latest_mail(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    hme = (request.query.get("hme") or request.query.get("email") or "").strip() or None
    only_codes = request.query.get("only_code") in ("1", "true", "yes") or request.query.get("only_codes") in ("1", "true", "yes")
    only_unread = request.query.get("only_unread") in ("1", "true", "yes")
    sync_first = request.query.get("sync") in ("1", "true", "yes")
    mark_read = request.query.get("mark_read") in ("1", "true", "yes")
    try:
        wait_seconds = max(0, min(120, int(request.query.get("wait", "0"))))
    except ValueError:
        wait_seconds = 0

    def _find_latest():
        conn = state.db()
        try:
            rows = list_messages(
                conn,
                only_codes=only_codes,
                limit=1,
                only_unread=only_unread,
                hme_address=hme,
            )
            if not rows:
                return None
            row = rows[0]
            if mark_read and not row["is_read"]:
                mark_messages_read(conn, [row["id"]])
                row = get_message(conn, row["id"]) or row
            return _full_message_payload(row, include_body=True)
        finally:
            conn.close()

    sync_error = None
    if sync_first:
        _, sync_error = await _sync_imap_if_configured(state, limit=50)

    matched = _find_latest()
    deadline = asyncio.get_running_loop().time() + wait_seconds
    while matched is None and wait_seconds > 0 and asyncio.get_running_loop().time() < deadline:
        remaining = deadline - asyncio.get_running_loop().time()
        await asyncio.sleep(min(3.0, max(0.5, remaining)))
        _, sync_error = await _sync_imap_if_configured(state, limit=50)
        matched = _find_latest()

    return web.json_response(
        {
            "ok": True,
            "found": matched is not None,
            "code": matched.get("code") if matched else None,
            "message": matched,
            "sync_error": sync_error,
        }
    )


async def handle_mail_by_address(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    email = request.match_info["email"].strip()
    if not email:
        return _json_error("Thiếu địa chỉ email")

    only_codes = request.query.get("only_codes") in ("1", "true", "yes")
    only_unread = request.query.get("only_unread") in ("1", "true", "yes")
    include_body = request.query.get("include_body") in ("1", "true", "yes")
    sync_first = request.query.get("sync") in ("1", "true", "yes")
    try:
        limit = max(1, min(500, int(request.query.get("limit", "50"))))
    except ValueError:
        limit = 50

    sync_error = None
    if sync_first:
        _, sync_error = await _sync_imap_if_configured(state, limit=100)

    conn = state.db()
    try:
        rows = list_messages(
            conn,
            only_codes=only_codes,
            limit=limit,
            only_unread=only_unread,
            hme_address=email,
        )
        items = [_full_message_payload(row, include_body=include_body) for row in rows]
    finally:
        conn.close()

    return web.json_response(
        {
            "ok": True,
            "email": email,
            "count": len(items),
            "messages": items,
            "sync_error": sync_error,
        }
    )


async def handle_mark_messages_read(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    try:
        data = await request.json()
    except Exception:
        return _json_error("Invalid JSON body")

    conn = state.db()
    try:
        if data.get("all"):
            cursor = conn.execute("UPDATE messages SET is_read = 1 WHERE is_read = 0")
            conn.commit()
            updated = cursor.rowcount
        else:
            ids = [int(item) for item in (data.get("ids") or [])]
            updated = mark_messages_read(conn, ids)
        unread = count_unread(conn)
    finally:
        conn.close()

    return web.json_response({"ok": True, "updated": updated, "unread_count": unread})


async def handle_export_csv(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    kind = request.match_info["kind"]
    if kind not in ("addresses", "messages"):
        return _json_error("Invalid export type", status=404)

    conn = state.db()
    try:
        if kind == "addresses":
            rows = conn.execute(
                f"SELECT {ADDRESS_COLUMNS} FROM addresses ORDER BY updated_at DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT received_at, hme_address, sender, subject, code, body_preview "
                "FROM messages ORDER BY COALESCE(received_at, created_at) DESC"
            ).fetchall()
    finally:
        conn.close()

    buf = io.StringIO()
    writer = csv.writer(buf)
    if rows:
        keys = list(rows[0].keys())
        writer.writerow(keys)
        for row in rows:
            writer.writerow([row[k] for k in keys])

    csv_bytes = buf.getvalue().encode("utf-8-sig")
    return web.Response(
        body=csv_bytes,
        headers={
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": f'attachment; filename="{kind}.csv"',
        },
    )


async def handle_export_addresses_txt(request: web.Request) -> web.Response:
    state: WebServerState = request.app[STATE_KEY]
    filter_state = request.query.get("state") or None
    if filter_state == "all":
        filter_state = None
    active_param = (request.query.get("active") or "all").lower()
    active_filter: Optional[bool]
    if active_param == "true":
        active_filter = True
    elif active_param == "false":
        active_filter = False
    else:
        active_filter = None
    query = (request.query.get("q") or "").strip() or None
    batch_id = (request.query.get("batch_id") or "").strip() or None
    account_id = (request.query.get("account_id") or "").strip() or None
    if account_id == "all":
        account_id = None
    include_time = request.query.get("include_time") in ("1", "true", "yes")

    conn = state.db()
    try:
        rows = list_addresses(
            conn,
            state=filter_state,
            limit=5000,
            active=active_filter,
            query=query,
            batch_id=batch_id,
            account_id=account_id,
        )
    finally:
        conn.close()

    lines = []
    for row in rows:
        if include_time:
            ts = row["created_at"] or ""
            try:
                dt = datetime.datetime.fromisoformat(ts).astimezone()
                ts = dt.strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                pass
            lines.append(f"{row['email']} | {ts}")
        else:
            lines.append(row["email"])

    body = "\n".join(lines)
    if body:
        body += "\n"
    return web.Response(
        text=body,
        headers={
            "Content-Type": "text/plain; charset=utf-8",
            "Content-Disposition": 'attachment; filename="addresses.txt"',
        },
    )


async def _background_mail_sync_loop(state: WebServerState) -> None:
    while True:
        try:
            await asyncio.sleep(15)
            raw = _read_raw_inbox_config(state.inbox_config_file)
            if raw and raw.get("provider") == "cloudflare_worker":
                await _sync_imap_if_configured(state, limit=100)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass


def create_app(
    cookie_file: str = DEFAULT_COOKIE_FILENAME,
    db_file: str = DEFAULT_DB_FILE,
    inbox_config_file: str = DEFAULT_INBOX_CONFIG_FILE,
    output_file: str = DEFAULT_EMAIL_FILENAME,
    region: str = DEFAULT_REGION,
    enable_background_tasks: bool = False,
) -> web.Application:
    app = web.Application(middlewares=[local_origin_middleware])
    state = WebServerState(
        cookie_file=cookie_file,
        db_file=db_file,
        inbox_config_file=inbox_config_file,
        output_file=output_file,
        region=region,
    )
    app[STATE_KEY] = state

    async def _on_startup(application: web.Application) -> None:
        if not enable_background_tasks:
            return
        st: WebServerState = application[STATE_KEY]
        st.bg_sync_task = asyncio.create_task(_background_mail_sync_loop(st))
        # Auto-resume batches that were still marked running before a restart
        conn = st.db()
        try:
            for row in list_batches(conn, limit=50):
                if row["state"] == "running" and int(row["reserved"]) < int(row["target"]):
                    rt = BatchRuntime()
                    st.batch_runtimes[row["id"]] = rt
                    rt.task = asyncio.create_task(_run_batch_worker(st, row["id"]))
        finally:
            conn.close()

    async def _on_shutdown(application: web.Application) -> None:
        await application[STATE_KEY].shutdown()

    app.on_startup.append(_on_startup)
    app.on_shutdown.append(_on_shutdown)

    app.router.add_get("/", handle_index)
    if STATIC_DIR.exists():
        app.router.add_static("/static", STATIC_DIR)

    app.router.add_get("/api/status", handle_status)
    app.router.add_get("/api/accounts", handle_list_accounts)
    app.router.add_get("/api/accounts/matrix", handle_accounts_matrix)
    app.router.add_post("/api/accounts", handle_create_account)
    app.router.add_post("/api/accounts/switch", handle_switch_account)
    app.router.add_delete("/api/accounts/{account_id}", handle_delete_account)
    app.router.add_get("/api/forward-to", handle_get_forward_to)
    app.router.add_post("/api/forward-to", handle_set_forward_to)
    app.router.add_post("/api/cookie", handle_save_cookie)
    app.router.add_post("/api/cookie/capture", handle_capture_cookie)
    app.router.add_get("/api/addresses", handle_list_addresses)
    app.router.add_post("/api/addresses/sync", handle_sync_addresses)
    app.router.add_post("/api/addresses/pick", handle_pick_unused_address)
    app.router.add_post("/api/addresses/bulk", handle_bulk_addresses)
    app.router.add_post("/api/generate", handle_generate)
    app.router.add_patch("/api/addresses/{email}", handle_patch_address)
    app.router.add_delete("/api/addresses/{email}", handle_delete_address)
    app.router.add_get("/api/batches", handle_list_batches)
    app.router.add_post("/api/batches", handle_create_batch)
    app.router.add_post("/api/batches/resume-all", handle_resume_all_batches)
    app.router.add_post("/api/batches/{batch_id}/{action}", handle_batch_action)
    app.router.add_delete("/api/batches/{batch_id}", handle_delete_batch)
    app.router.add_get("/api/inbox/config", handle_get_inbox_config)
    app.router.add_post("/api/inbox/config", handle_save_inbox_config)
    app.router.add_post("/api/inbox/sync", handle_sync_inbox)
    app.router.add_get("/api/inbox/messages", handle_list_messages)
    app.router.add_get("/api/inbox/messages/{message_id}", handle_get_message)
    app.router.add_delete("/api/inbox/messages/{message_id}", handle_delete_message)
    app.router.add_get("/api/inbox/latest", handle_latest_mail)
    app.router.add_get("/api/mail/latest", handle_latest_mail)
    app.router.add_get("/api/mail/{email}", handle_mail_by_address)
    app.router.add_post("/api/inbox/messages/read", handle_mark_messages_read)
    app.router.add_get("/api/export/addresses.txt", handle_export_addresses_txt)
    app.router.add_get("/api/export/{kind}.csv", handle_export_csv)

    return app


def _is_port_open(host: str, port: int) -> bool:
    check_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    try:
        with socket.create_connection((check_host, port), timeout=0.5):
            return True
    except OSError:
        return False


def run_web_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    cookie_file: str = DEFAULT_COOKIE_FILENAME,
    db_file: str = DEFAULT_DB_FILE,
    inbox_config_file: str = DEFAULT_INBOX_CONFIG_FILE,
    output_file: str = DEFAULT_EMAIL_FILENAME,
    region: str = DEFAULT_REGION,
    open_browser: bool = True,
) -> None:
    url = f"http://{host}:{port}"
    if _is_port_open(host, port):
        print(f"HideMyEmail Web Manager đã đang chạy sẵn tại: {url}")
        if open_browser:
            webbrowser.open(url)
        return

    app = create_app(
        cookie_file=cookie_file,
        db_file=db_file,
        inbox_config_file=inbox_config_file,
        output_file=output_file,
        region=region,
        enable_background_tasks=True,
    )
    print(f"HideMyEmail Web Manager đang chạy tại: {url}")
    print("Nhấn Ctrl+C để dừng server.")
    if open_browser:
        webbrowser.open(url)
    web.run_app(app, host=host, port=port, print=None)
