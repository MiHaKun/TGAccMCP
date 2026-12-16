# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp>=1.30.0,<2"]
# ///
"""Optional stdio MCP client for the authenticated Telegram Desktop REST API."""
import asyncio
import errno
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import stat
import tempfile
import time
from uuid import UUID
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from tdesktop_config import (ConfigurationError, SetupProcess, defaults, load_settings,
                             launch_arguments, validate_connection)
from tdesktop_import import ImportProcess, authorized_ids


MAX_FILE_BYTES = 200 * 1024 * 1024
CHUNK_BYTES = 1024 * 1024
LOCAL_TOOLS = {"initialize_config", "load_account", "list_accounts", "switch_account", "upload_local_file", "download_local_file"}
UPDATED_TOOLS = {"get_channel_recommendations", "get_gram_wallet", "send_gram_transfer",
                 "set_chat_public_username", "make_chat_private",
                 "get_inline_bot_results", "send_inline_bot_result"}
PAYMENT_RECOVERY = ("Check the wallet transaction history and the existing receipt. If you explicitly replay the request, "
                    "keep the same account_id, request_id, address and amount_nano; never generate a new UUID for this payment.")


def validate_gram_transfer(arguments):
    request_id = arguments.get("request_id")
    if not isinstance(request_id, str) or not re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", request_id) or not UUID(request_id).int:
        raise ValueError("request_id must be a nonzero hyphenated UUID; reuse it for the same payment")
    amount = arguments.get("amount_nano")
    if not isinstance(amount, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", amount) or int(amount) > 9223372036854775807:
        raise ValueError("amount_nano must be a positive int64 decimal string; 1 Gram = 1000000000 nanoGram")
    address = arguments.get("address")
    if not isinstance(address, str) or not address.strip():
        raise ValueError("address must be a nonempty mainnet TON wallet address")


class DesktopError(ValueError):
    def __init__(self, kind, message, *, status=None, detail=None):
        super().__init__(message)
        self.kind, self.status, self.detail = kind, status, detail


def account_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:(?:prod|test)-)?[0-9]+", value):
        raise ValueError("Select account_id from list_accounts")
    return value


def tool_result(value, content=None, *, error=False):
    if content is None:
        content = [types.TextContent(type="text", text=json.dumps(value, ensure_ascii=False))]
    return types.CallToolResult(content=content, structuredContent=value if isinstance(value, dict) else {"result": value},
                                isError=error)


def redact(value, token):
    if isinstance(value, str):
        return value.replace(token, "[redacted]") if token else value
    if isinstance(value, list):
        return [redact(item, token) for item in value]
    if isinstance(value, dict):
        return {redact(key, token): redact(item, token) for key, item in value.items()}
    return value


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Desktop:
    def __init__(self):
        self.configuration_error = None
        try:
            self.settings = load_settings()
        except ConfigurationError as error:
            self.settings = defaults()
            self.configuration_error = str(error)
        self.base = self.settings["TDESKTOP_BASE_URL"].strip().rstrip("/")
        self.token = self.settings["TDESKTOP_AUTH_TOKEN"]
        self.start_lock = asyncio.Lock()
        self.next_start = 0.0
        self.child = None
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def check_connection_settings(self):
        if self.configuration_error:
            raise ConfigurationError(self.configuration_error)
        return validate_connection(self.settings)

    def open(self, path, *, data=None, method=None, headers=None, timeout=190):
        self.check_connection_settings()
        request = Request(self.base + path, data=data, method=method, headers={
            **(headers or {}), "Authorization": "Bearer " + self.token,
        })
        try:
            return self.opener.open(request, timeout=timeout)
        except HTTPError as error:
            with error:
                detail = error.read(65536).decode(errors="replace")
            try:
                detail = json.loads(detail)
            except ValueError:
                pass
            detail = redact(detail, self.token)
            raise DesktopError("http", f"Desktop HTTP {error.code}", status=error.code, detail=detail) from None

    @staticmethod
    def json_response(response):
        try:
            result = json.load(response)
        except (ValueError, UnicodeError):
            raise DesktopError("protocol", "Desktop returned invalid JSON") from None
        if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
            raise DesktopError("protocol", "Desktop returned an invalid response envelope")
        if result["ok"] is not True:
            raise DesktopError("desktop", "Desktop reported an unsuccessful response", detail=result)
        return result

    def request(self, path, body=None, *, timeout=190):
        data = None if body is None else json.dumps(body).encode()
        with self.open(path, data=data, headers={"Content-Type": "application/json"}, timeout=timeout) as response:
            return self.json_response(response)

    def local_path(self, value, *, writing=False):
        root = self.settings["TDESKTOP_TRANSFER_DIR"]
        if not root:
            raise ConfigurationError("Configure TDESKTOP_TRANSFER_DIR with initialize_config to enable local file transfers")
        candidate = Path(root).expanduser()
        if not candidate.is_absolute() or not candidate.is_dir():
            raise ConfigurationError("TDESKTOP_TRANSFER_DIR must be an existing absolute directory; use initialize_config")
        transfer_root = candidate.resolve(strict=True)
        if not isinstance(value, str) or not value or "\x00" in value:
            raise ValueError("local_path must be a nonempty path inside TDESKTOP_TRANSFER_DIR")
        path = Path(value)
        if not path.is_absolute():
            path = transfer_root / path
        path = path.resolve(strict=not writing)
        try:
            relative = path.relative_to(transfer_root)
        except ValueError:
            raise ValueError("local_path is outside TDESKTOP_TRANSFER_DIR") from None
        if not relative.parts or any(":" in part for part in relative.parts):
            raise ValueError("local_path must name a regular file inside TDESKTOP_TRANSFER_DIR")
        if writing:
            if path.exists():
                raise FileExistsError("Destination already exists; choose a new local_path")
            if not path.parent.is_dir():
                raise ValueError("Destination parent directory must already exist")
        elif not path.is_file():
            raise ValueError("Upload source must be a regular file")
        return path

    def slot_path(self, value, account, direction):
        if not isinstance(value, str):
            raise ValueError("Desktop transfer URL is missing")
        url, base = urlsplit(value), urlsplit(self.base)
        origin = lambda u: (u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80))
        if (url.username or url.password or url.query or url.fragment
                or (url.netloc and origin(url) != origin(base))
                or (url.scheme and not url.netloc)):
            raise ValueError("Transfer URL must belong to the configured desktop origin")
        pattern = rf"/mtp/accounts/{re.escape(account)}/{direction}/[a-zA-Z0-9-]+"
        if not re.fullmatch(pattern, url.path):
            raise ValueError("Transfer URL must name a slot for the selected account")
        return url.path

    def upload_local_file(self, account, local_path):
        path = self.local_path(local_path)
        digest = hashlib.sha256()
        with path.open("rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_FILE_BYTES:
                raise ValueError("Upload must be a regular file of 1 byte to 200 MiB")
            slot = self.request(f"/mtp/accounts/{account}/tools/prepare_upload", {"filename": path.name}).get("result")
            if not isinstance(slot, dict):
                raise DesktopError("protocol", "Desktop returned an invalid upload slot")
            target = self.slot_path(slot.get("upload_url"), account, "uploads")
            if not isinstance(slot.get("file_path"), str) or not slot["file_path"]:
                raise DesktopError("protocol", "Upload slot is missing file_path")
            def chunks():
                remaining = info.st_size
                while remaining:
                    chunk = source.read(min(CHUNK_BYTES, remaining))
                    if not chunk:
                        raise DesktopError("transfer", "Upload source changed during transfer")
                    remaining -= len(chunk)
                    digest.update(chunk)
                    yield chunk
            with self.open(target, method="PUT", data=chunks(), headers={
                "Content-Type": "application/octet-stream", "Content-Length": str(info.st_size),
            }) as response:
                self.json_response(response)
        return {"account_id": account, "file_path": slot["file_path"], "size_bytes": info.st_size,
                "sha256": digest.hexdigest()}

    def download_local_file(self, account, download_url, local_path):
        target = self.slot_path(download_url, account, "downloads")
        path = self.local_path(local_path, writing=True)
        digest, size = hashlib.sha256(), 0
        temporary = None
        try:
            with self.open(target) as response:
                length = response.headers.get("Content-Length")
                expected = int(length) if length is not None else None
                if expected is not None and not 0 <= expected <= MAX_FILE_BYTES:
                    raise ValueError("Download exceeds the 200 MiB limit or has an invalid length")
                with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".tdesktop-", delete=False) as output:
                    temporary = Path(output.name)
                    while chunk := response.read(CHUNK_BYTES):
                        size += len(chunk)
                        if size > MAX_FILE_BYTES:
                            raise ValueError("Download exceeds the 200 MiB limit")
                        output.write(chunk)
                        digest.update(chunk)
                if expected is not None and size != expected:
                    raise DesktopError("transfer", "Download ended before Content-Length bytes arrived")
            # Publish a complete file atomically; never overwrite an existing destination.
            os.link(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return {"account_id": account, "local_path": str(path), "size_bytes": size, "sha256": digest.hexdigest()}

    async def accounts(self, *, allow_start=True):
        _, local = self.check_connection_settings()
        async with self.start_lock:
            try:
                return await asyncio.to_thread(self.request, "/mtp/accounts", timeout=5)
            except URLError as error:
                refused = getattr(error.reason, "errno", None) in (errno.ECONNREFUSED, 10061)
                if (not allow_start or not refused or not local or self.settings["TDESKTOP_AUTOSTART"] != "1"
                    or self.next_start > time.monotonic() or (self.child is not None and self.child.poll() is None)):
                    raise
            command = launch_arguments(self.settings)
            child_env = os.environ.copy()
            child_env.pop("TDESKTOP_AUTH_TOKEN", None)
            options = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
                       if os.name == "nt" else {"start_new_session": True})
            self.child = subprocess.Popen(command, cwd=str(Path(command[0]).parent), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=child_env, **options)
            self.next_start = time.monotonic() + 30
            deadline = time.monotonic() + 25
            while True:
                await asyncio.sleep(.5)
                try:
                    return await asyncio.to_thread(self.request, "/mtp/accounts", timeout=5)
                except URLError:
                    if time.monotonic() >= deadline:
                        raise


async def main():
    desktop = Desktop()
    server = Server("tdesktop-rest")
    # Hosts may snapshot tools at initialization and ignore list_changed notifications.
    # Publish the versioned contract before configuration; the REST server validates
    # availability and authorization when a tool is actually called.
    catalog = {row["name"]: row for row in json.loads(
        Path(__file__).with_name("tdesktop_tools.json").read_text("utf-8")) if row["name"] not in LOCAL_TOOLS}
    setup = SetupProcess()
    importer = ImportProcess()

    def current_desktop():
        nonlocal desktop
        candidate = Desktop()
        if (candidate.settings, candidate.configuration_error) != (desktop.settings, desktop.configuration_error):
            # Keep in-flight calls bound to their original settings and prevent duplicate launches.
            candidate.child, candidate.next_start = desktop.child, desktop.next_start
            candidate.start_lock = desktop.start_lock
            desktop = candidate
        return desktop

    @server.list_tools()
    async def list_tools():
        tools = [types.Tool(name="list_accounts", description="List accounts in this desktop instance.",
                            inputSchema={"type": "object", "properties": {}, "additionalProperties": False})]
        tools.insert(0, types.Tool(name="initialize_config",
            description="Open a local Tkinter window to configure Telegram REST, token, file directory and optional "
            "client EXE/workdir. Always available when configuration is missing or Desktop is offline. "
            "Use action=open to show the window, then let the user fill it in; never request their token in chat. "
            "Returns immediately. Use action=status after the user finishes to reload and test the saved settings. "
            "No Telegram messages are sent; status does not launch Telegram.",
            inputSchema={"type": "object", "properties": {"action": {"type": "string", "enum": ["open", "status"], "default": "open"}},
                         "additionalProperties": False}))
        tools.append(types.Tool(
            name="load_account",
            description="Import your own Telegram account through a local window. action=open opens a form for a "
            "Telethon StringSession or local session file; never ask for credentials in chat or tool arguments. "
            "The user submits once in the window. May activate Telegram's login UI. action=status reads submission "
            "and new account authorization status without resubmitting. accepted does not mean authorized. "
            "Do not automatically retry an uncertain import or export existing sessions.",
            inputSchema={"type": "object", "properties": {"action": {"type": "string", "enum": ["open", "status"], "default": "open"}},
                         "additionalProperties": False},
        ))
        tools.append(types.Tool(
            name="switch_account",
            description="Switch the visible Telegram Desktop window to this account.",
            inputSchema={"type": "object", "properties": {"account_id": {"type": "string"}},
                         "required": ["account_id"], "additionalProperties": False},
        ))
        for name, description, properties in (
            ("upload_local_file", "Copy a host file from TDESKTOP_TRANSFER_DIR into this desktop account. "
             "Returns file_path for a separate send_file call; does not send a Telegram message.",
             {"local_path": {"type": "string", "description": "Absolute or transfer-directory-relative source file."}}),
            ("download_local_file", "Save a download_media slot to TDESKTOP_TRANSFER_DIR on this MCP host. "
             "Never overwrites an existing file. Maximum 200 MiB.",
             {"download_url": {"type": "string", "description": "download_url returned by this account's download_media."},
              "local_path": {"type": "string", "description": "New destination file; parent directory must exist."}}),
        ):
            properties = {"account_id": {"type": "string"}, **properties}
            tools.append(types.Tool(name=name, description=description, inputSchema={
                "type": "object", "properties": properties, "required": list(properties), "additionalProperties": False,
            }))
        for row in catalog.values():
            schema = dict(row["inputSchema"])
            schema["properties"] = {**schema.get("properties", {}), "account_id": {
                "type": "string", "description": "Use account_id from list_accounts (prod-ID or test-ID).",
            }}
            schema["required"] = [*schema.get("required", []), "account_id"]
            schema["additionalProperties"] = False
            description = row["description"]
            if row["name"] == "start_bot":
                description += " When the user asks to start a bot or enter start, use this tool for /start, not plain text start."
            elif row["name"] == "get_inline_bot_results":
                description += (" The bot receives the query. For a same_peer switch-inline button, use the originating "
                                "inline bot, current chat and button query, which may be empty. Keep each page's query_id as a string.")
            elif row["name"] == "send_inline_bot_result":
                description += (" Only send an authorized selection. Preserve both IDs as strings, including case. "
                                "On timeout check the chat before retrying, as a repeat may send a duplicate.")
            elif row["name"] == "send_gram_transfer":
                description += (" This performs a real payment using the desktop wallet's existing signing authorization. "
                    "Only call for a user-authorized account, recipient and amount. Never request a seed phrase or private key. "
                    "submitted is not chain confirmation; submission_unknown must not be treated as failure or retried with a new UUID. "
                    + PAYMENT_RECOVERY)
            elif row["name"] == "get_gram_wallet":
                description += " Read-only: does not create a wallet. missing, creating and unavailable are distinct from a ready wallet with zero balance."
            elif row["name"] == "make_chat_private":
                description += " Public aliases are disabled; existing invite links are managed separately. On partial failure, verify using the numeric chat ID before retrying."
            tools.append(types.Tool(name=row["name"], description=description, inputSchema=schema))
        return tools

    async def dispatch(name, arguments, desktop):
        arguments = dict(arguments or {})
        if name == "initialize_config":
            action = arguments.pop("action", "open")
            if arguments or action not in ("open", "status"):
                raise ValueError("initialize_config only accepts action=open or action=status")
            if action == "open":
                state = setup.open()
                return tool_result({"ok": True, "setup_status": state,
                    "next_action": "Let the user fill in the local window. After they save or cancel, call initialize_config with action=status. Do not ask for the token in chat."})
            state = setup.status()
            if state == "open":
                return tool_result({"ok": True, "setup_status": state,
                                    "next_action": "Wait for the user to finish the local window; do not repeatedly reopen or poll it."})
            if state in ("tk_unavailable", "failed"):
                raise DesktopError("configuration_ui", "The setup window could not start. Use a Python installation with working Tkinter/Tcl support; verify TDESKTOP_CONFIG_FILE is an absolute writable path.")
            accounts = await desktop.accounts(allow_start=False)
            rows = accounts.get("accounts")
            if not isinstance(rows, list):
                raise DesktopError("protocol", "Desktop account list is missing")
            warnings = []
            try:
                if desktop.settings["TDESKTOP_TRANSFER_DIR"]:
                    root = Path(desktop.settings["TDESKTOP_TRANSFER_DIR"])
                    if not root.is_absolute() or not root.is_dir():
                        warnings.append("Invalid transfer directory; use initialize_config to choose an existing directory.")
                if desktop.settings["TDESKTOP_AUTOSTART"] == "1":
                    launch_arguments(desktop.settings)
            except ConfigurationError as error:
                warnings.append(str(error))
            return tool_result({"ok": True, "setup_status": setup.status(), "connected": True,
                "authorized_accounts": sum(bool(row.get("authorized")) for row in rows if isinstance(row, dict)),
                "autostart": desktop.settings["TDESKTOP_AUTOSTART"] == "1", "warnings": warnings,
                "next_action": "Saved settings are active. Account tools are already listed and can be called directly. Use list_accounts to select an account or launch the configured client when offline."})
        elif name == "load_account":
            action = arguments.pop("action", "open")
            if arguments or action not in ("open", "status"):
                raise ValueError("load_account only accepts action=open or action=status")
            if action == "open":
                _, local = desktop.check_connection_settings()
                if not local:
                    raise ConfigurationError("Account import currently requires a localhost REST address")
                return tool_result({"ok": True, "import_status": importer.open(),
                    "next_action": "Let the user enter their session in the local window and submit. Then use load_account(action=status). Do not ask for credentials in chat."})
            state = importer.status()
            phase = state["state"]
            value = {"ok": phase not in ("failed", "rejected", "outcome_unknown"), "import_status": phase,
                     "outcome_unknown": phase == "outcome_unknown"}
            for key in ("reason", "submitted", "http_status"):
                if key in state:
                    value[key] = state[key]
            if phase in ("accepted", "outcome_unknown") and "before" in state:
                if state["base_url"] != desktop.base:
                    value.update(verification="configuration_changed", next_action="Restore the original REST endpoint to check authorization. Do not resubmit the import.")
                else:
                    after = authorized_ids(await desktop.accounts(allow_start=False))
                    added = sorted(set(after) - set(state["before"]))
                    value.update(new_authorized_account_ids=added,
                        verification="new_authorized_accounts_observed" if added else "awaiting_authorization",
                        next_action="New authorized accounts were observed since submission. Use list_accounts to inspect them; concurrent imports cannot be attributed automatically."
                        if added else "The import is not yet verified. Check Telegram's login UI, then query status again. Do not resubmit automatically.")
            elif phase == "open":
                value["next_action"] = "Wait for the user to finish the local import window; do not poll repeatedly."
            elif phase in ("failed", "rejected", "outcome_unknown"):
                value["next_action"] = "Check Telegram and list_accounts before another import; the request is never retried automatically. Repair Tkinter if reason=tk_unavailable, or initialize_config for connection issues."
            else:
                value["next_action"] = "Use action=open only when the user wants to import an account."
            if not value["ok"]:
                value["error"] = {"kind": "account_import", "tool": "load_account", "reason": value.get("reason"),
                                  "outcome_unknown": value["outcome_unknown"], "retryable": False,
                                  "next_action": value["next_action"]}
            return tool_result(value, error=not value["ok"])
        elif name == "list_accounts":
            if arguments:
                raise ValueError("list_accounts takes no arguments")
            result = await desktop.accounts()
        else:
            account = account_id(arguments.pop("account_id", ""))
            if name == "switch_account":
                if arguments:
                    raise ValueError("switch_account only takes account_id")
                result = await asyncio.to_thread(desktop.request, "/ui/accounts/active", {"account_id": account})
            elif name in ("upload_local_file", "download_local_file"):
                required = {"local_path"} | ({"download_url"} if name == "download_local_file" else set())
                if set(arguments) != required:
                    raise ValueError(f"{name} requires {', '.join(sorted(required))}")
                value = await asyncio.to_thread(getattr(desktop, name), account, **arguments)
                return tool_result(value)
            else:
                if name not in catalog:
                    raise ValueError("Unknown tool; use a tool from this plugin's published catalog")
                if name == "send_gram_transfer":
                    validate_gram_transfer(arguments)
                path = f"/mtp/accounts/{account}/tools/{quote(name, safe='')}"
                result = await asyncio.to_thread(desktop.request, path, arguments)
        value = result.get("result", result)
        if name == "send_gram_transfer":
            if not isinstance(value, dict) or value.get("status") not in ("submitted", "submission_unknown"):
                raise DesktopError("protocol", "Desktop returned an unrecognized payment receipt", detail=value)
            if value["status"] == "submission_unknown":
                return tool_result({**value, "outcome_unknown": True,
                    "error": {"kind": "payment_submission", "tool": name, "account_id": account,
                              "request_id": arguments["request_id"], "outcome_unknown": True,
                              "retryable": False, "next_action": PAYMENT_RECOVERY}}, error=True)
            return tool_result({**value, "next_action": "The payment was submitted, not confirmed on-chain. Check the wallet transaction history for final status."})
        if isinstance(value, dict) and value.get("type") == "image":
            return tool_result(value, [types.ImageContent(type="image", mimeType=value["mimeType"], data=value["data"])])
        if isinstance(value, dict) and value.get("type") == "resource":
            return tool_result(value, [types.EmbeddedResource(type="resource", resource=types.BlobResourceContents(
                uri="file:///telegram-attachment", mimeType=value["mimeType"], blob=value["data"]))])
        if isinstance(value, dict) and "frames" in value:
            return tool_result(value, [types.TextContent(type="text", text=json.dumps(
                {k: v for k, v in value.items() if k != "frames"}, ensure_ascii=False)),
                *(types.ImageContent(type="image", mimeType=f["mimeType"], data=f["data"]) for f in value["frames"])])
        return tool_result(value)

    @server.call_tool()
    async def call_tool(name, arguments):
        selected_desktop = current_desktop()
        try:
            return await dispatch(name, arguments, selected_desktop)
        except (ValueError, OSError, HTTPException) as error:
            reason = error.reason if isinstance(error, URLError) else error
            status = error.status if isinstance(error, DesktopError) else None
            timeout = isinstance(reason, TimeoutError) or status == 504
            transport = isinstance(error, (URLError, HTTPException, ConnectionError, TimeoutError))
            read_only = name in ("initialize_config", "load_account", "list_accounts", "download_local_file") or catalog.get(name, {}).get("http", {}).get("method") == "GET"
            uncertain = timeout or transport or (status is not None and status >= 500) or (
                isinstance(error, DesktopError) and error.kind in ("protocol", "transfer"))
            unknown = not read_only and uncertain
            kind = ("configuration" if isinstance(error, ConfigurationError) else "timeout" if timeout else error.kind if isinstance(error, DesktopError)
                    else "transport" if transport else "local_io" if isinstance(error, OSError) else "invalid_arguments")
            detail = {"kind": kind, "message": redact(str(error), selected_desktop.token),
                      "tool": name, "account_id": (arguments or {}).get("account_id"),
                      "http_status": status, "outcome_unknown": unknown,
                      "retryable": read_only and uncertain,
                      "next_action": "Inspect the destination state before retrying; the operation may have completed."
                      if unknown else "Retry the read if appropriate." if read_only and uncertain else "Correct the error before retrying."}
            if isinstance(error, DesktopError) and error.detail is not None:
                detail["desktop_error"] = redact(error.detail, selected_desktop.token)
            if kind == "configuration_ui":
                detail["next_action"] = "Repair the Python Tkinter runtime or config-file path before reopening setup."
            elif kind == "configuration" or transport or status in (401, 403, 404):
                detail["recovery_tool"] = "initialize_config"
                if not unknown:
                    detail["next_action"] = "Call initialize_config(action=open) to repair local settings, or start/unlock Telegram and enable its REST API."
            if name in UPDATED_TOOLS and status == 404:
                detail.pop("recovery_tool", None)
                detail["next_action"] = "Check the desktop API tool catalog and the selected resource. This tool requires a desktop version that supports it; update the client if it is absent."
            if name == "send_inline_bot_result":
                if unknown:
                    detail.pop("recovery_tool", None)
                    detail["next_action"] = "Check the destination chat history before retrying. A repeat may send a duplicate."
                elif status == 400 and "QUERY_ID_INVALID" in str(detail).upper():
                    detail["next_action"] = "Query the same bot again in the same account and chat, then reselect a result from the new page."
            if name in ("set_chat_public_username", "make_chat_private"):
                if status == 403 or unknown:
                    detail.pop("recovery_tool", None)
                    detail["next_action"] = "Check this account's administrator permissions and read the chat back by numeric ID before retrying; visibility changes may have partially completed."
            if name == "send_gram_transfer":
                detail["request_id"] = (arguments or {}).get("request_id")
                if unknown or status == 409:
                    detail["next_action"] = PAYMENT_RECOVERY
                elif status == 403:
                    detail.pop("recovery_tool", None)
                    detail["next_action"] = "Check the wallet error and unlock the selected account's wallet in Telegram if required. Do not send wallet secrets to this tool. " + PAYMENT_RECOVERY
            if name == "initialize_config":
                detail["setup_status"] = setup.status()
            return tool_result({"ok": False, "error": detail}, error=True)

    try:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())
    finally:
        setup.close()
        importer.close()


if __name__ == "__main__":
    asyncio.run(main())
