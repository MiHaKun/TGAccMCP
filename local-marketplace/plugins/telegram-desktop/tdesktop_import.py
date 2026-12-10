"""Local account-import form. Session credentials never cross the MCP tool boundary."""
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from tdesktop_config import ConfigurationError, SetupProcess, config_path, load_settings, validate_connection


def authorized_ids(value):
    if not isinstance(value, dict) or value.get("ok") is not True or not isinstance(value.get("accounts"), list):
        raise ValueError("Invalid account response")
    result = sorted({row["account_id"] for row in value["accounts"] if isinstance(row, dict)
                   and row.get("authorized") is True and isinstance(row.get("account_id"), str)
                   and re.fullmatch(r"(?:prod|test)-[0-9]{1,20}", row["account_id"])})
    if len(result) > 100:
        raise ValueError("Account response exceeds import verification limit")
    return result


def request_json(values, path, body=None):
    base, local = validate_connection(values)
    if not local:
        raise ConfigurationError("Account import requires a localhost REST address")
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = Request(base + path, data=data, headers={"Authorization": "Bearer " + values["TDESKTOP_AUTH_TOKEN"],
                                                     "Content-Type": "application/json"})
    with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=15) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("Response too large")
    return json.loads(raw)


def validate_source(source, value):
    value = value.strip()
    if source == "session_string":
        if not value or len(value) > 8192 or not value.isascii() or any(c.isspace() for c in value):
            raise ValueError("请粘贴完整的 Telethon StringSession，不要包含空格或换行。")
    elif source == "session_path":
        path = Path(value)
        if not value or not path.is_absolute() or not path.is_file():
            raise ValueError("请选择本机已有的 Telethon 会话文件。")
    else:
        raise ValueError("请选择一种导入方式。")
    return {source: value}


def submit_import(values, source, value):
    """One POST only. Return allowlisted metadata, never server error bodies or input."""
    try:
        body = validate_source(source, value)
        base, local = validate_connection(values)
        if not local:
            return {"state": "failed", "reason": "local_endpoint_required"}
        before = authorized_ids(request_json(values, "/mtp/accounts"))
    except HTTPError as error:
        error.close()
        return {"state": "failed", "reason": "preflight_failed", "submitted": False}
    except Exception:
        # Preflight failure means the import was never submitted.
        return {"state": "failed", "reason": "preflight_failed", "submitted": False}
    common = {"base_url": base, "before": before, "submitted": True}
    try:
        result = request_json(values, "/ui/accounts/load", body)
        if not isinstance(result, dict) or result.get("ok") is not True:
            return {**common, "state": "rejected", "reason": "desktop_rejected"}
        if result.get("accepted") is not True:
            return {**common, "state": "outcome_unknown", "reason": "unexpected_response"}
        return {**common, "state": "accepted"}
    except HTTPError as error:
        code = error.code
        error.close()
        return {**common, "state": "rejected" if 400 <= code < 500 else "outcome_unknown",
                "reason": "http_error", "http_status": code}
    except Exception:
        return {**common, "state": "outcome_unknown", "reason": "connection_or_response_error"}
    finally:
        body.clear()


class ImportProcess(SetupProcess):
    def __init__(self):
        super().__init__()
        self.result = None

    def status(self):
        if self.result is not None:
            return dict(self.result)
        if self.child is None:
            return {"state": "not_opened"}
        code = self.child.poll()
        if code is None:
            return {"state": "open"}
        if code == 3:
            self.result = {"state": "failed", "reason": "tk_unavailable", "submitted": False}
        else:
            try:
                raw = self.child.stdout.read(4097)
                if code != 0 or len(raw) > 4096:
                    raise ValueError()
                result = json.loads(raw)
                if result.get("state") not in {"cancelled", "failed", "rejected", "accepted", "outcome_unknown"}:
                    raise ValueError()
                # Never forward arbitrary child output, paths, names, or session material.
                clean = {"state": result["state"]}
                if isinstance(result.get("submitted"), bool):
                    clean["submitted"] = result["submitted"]
                if result.get("reason") in {"local_endpoint_required", "preflight_failed", "desktop_rejected",
                        "unexpected_response", "http_error", "connection_or_response_error"}:
                    clean["reason"] = result["reason"]
                if isinstance(result.get("http_status"), int) and 400 <= result["http_status"] <= 599:
                    clean["http_status"] = result["http_status"]
                if clean["state"] in {"accepted", "rejected", "outcome_unknown"}:
                    base = result["base_url"]
                    # Validate the endpoint independently without needing the real credential.
                    _, local = validate_connection({"TDESKTOP_BASE_URL": base, "TDESKTOP_AUTH_TOKEN": "validation-only"})
                    if not local or not isinstance(result["before"], list) or len(result["before"]) > 100:
                        raise ValueError()
                    if not all(isinstance(x, str) and re.fullmatch(r"(?:prod|test)-[0-9]{1,20}", x) for x in result["before"]):
                        raise ValueError()
                    clean.update(base_url=base, before=result["before"])
                self.result = clean
            except Exception:
                self.result = {"state": "outcome_unknown", "reason": "window_exit_unconfirmed"}
        if self.child.stdout is not None:
            self.child.stdout.close()
        return dict(self.result)

    def open(self):
        if self.child is not None and self.child.poll() is None:
            return "already_open"
        if self.child is not None:
            self.status()
        self.result = None
        env = os.environ.copy()
        env["TDESKTOP_CONFIG_FILE"] = str(config_path())
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        self.child = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--gui"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, **options)
        return "opened"

    def close(self):
        super().close()
        if self.child is not None and self.child.stdout is not None:
            self.child.stdout.close()


class ImportWindow:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk
        self.root, self.busy = root, False
        self.result = {"state": "cancelled", "submitted": False}
        self.events = queue.Queue()
        self.source = tk.StringVar(value="session_string")
        self.value = tk.StringVar()
        self.status = tk.StringVar(value="凭据只在本机提交给 Telegram REST，不写入 MCP 配置或聊天。")
        root.title("TGAccMCP · 导入账号")
        root.protocol("WM_DELETE_WINDOW", self.cancel)
        box = ttk.Frame(root, padding=20)
        box.grid(sticky="nsew")
        root.columnconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        ttk.Label(box, text="导入你自己的 Telegram 会话", font=("Microsoft YaHei UI", 14, "bold")).grid(row=0, column=0, columnspan=2, sticky="w")
        modes = ttk.Frame(box)
        modes.grid(row=1, column=0, columnspan=2, sticky="w", pady=12)
        self.radios = [ttk.Radiobutton(modes, text=label, variable=self.source, value=value, command=self.change_source)
                       for label, value in (("会话字符串", "session_string"), ("Telethon 会话文件", "session_path"))]
        for radio in self.radios:
            radio.pack(side="left", padx=(0, 18))
        self.entry = ttk.Entry(box, textvariable=self.value, show="●", width=68)
        self.entry.grid(row=2, column=0, sticky="ew")
        self.browse_button = ttk.Button(box, text="选择文件…", command=self.browse, state="disabled")
        self.browse_button.grid(row=2, column=1, padx=(10, 0))
        ttk.Label(box, text="提交会在 Telegram 中添加账号并进入登录流程，可能切换前台。\n接口接受请求不等于授权成功；提交后请完成客户端提示，再查询导入状态。",
                  wraplength=640).grid(row=3, column=0, columnspan=2, sticky="w", pady=15)
        ttk.Label(box, textvariable=self.status, wraplength=640).grid(row=4, column=0, columnspan=2, sticky="w")
        buttons = ttk.Frame(box)
        buttons.grid(row=5, column=0, columnspan=2, sticky="e", pady=(15, 0))
        self.cancel_button = ttk.Button(buttons, text="取消", command=self.cancel)
        self.cancel_button.pack(side="left", padx=6)
        self.submit_button = ttk.Button(buttons, text="导入账号", command=self.submit)
        self.submit_button.pack(side="left")
        root.after(100, self.poll)

    def change_source(self):
        self.value.set("")
        string_mode = self.source.get() == "session_string"
        self.entry.configure(show="●" if string_mode else "")
        self.browse_button.configure(state="disabled" if string_mode else "normal")

    def browse(self):
        from tkinter import filedialog
        path = filedialog.askopenfilename(parent=self.root, title="选择自己的 Telethon 会话文件",
                                         filetypes=[("Telethon 会话", "*.session"), ("全部文件", "*.*")])
        if path:
            self.value.set(path)

    def submit(self):
        if self.busy:
            return
        source, value = self.source.get(), self.value.get().strip()
        try:
            validate_source(source, value)
            values = load_settings()
            _, local = validate_connection(values)
            if not local:
                raise ConfigurationError("导入账号目前只支持本机 REST 地址。")
        except (ValueError, OSError):
            self.status.set("请检查输入及本机连接配置；文件必须存在，字符串不得为空或包含空白。必要时先运行初始化配置。")
            return
        self.busy = True
        self.value.set("")
        for widget in [self.entry, self.browse_button, self.submit_button, self.cancel_button, *self.radios]:
            widget.configure(state="disabled")
        self.status.set("正在提交一次导入请求，请勿重复操作；完成后窗口会关闭。")
        def work():
            self.events.put(submit_import(values, source, value))
        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        try:
            self.result = self.events.get_nowait()
        except queue.Empty:
            self.root.after(100, self.poll)
            return
        self.root.destroy()

    def cancel(self):
        if not self.busy:
            self.value.set("")
            self.root.destroy()


def main():
    try:
        import tkinter as tk
        root = tk.Tk()
    except Exception:
        return 3
    try:
        window = ImportWindow(root)
        root.mainloop()
        print(json.dumps(window.result, ensure_ascii=True), flush=True)
        return 0
    except Exception:
        root.destroy()
        return 4


if __name__ == "__main__":
    if sys.argv[1:] != ["--gui"]:
        raise SystemExit("Run with --gui to import")
    raise SystemExit(main())
