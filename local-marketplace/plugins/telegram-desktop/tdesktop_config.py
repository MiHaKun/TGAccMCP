"""Local configuration and Tkinter setup. No MCP dependency; never prints credentials."""
import base64
import ctypes
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


FIELDS = ("TDESKTOP_BASE_URL", "TDESKTOP_AUTH_TOKEN", "TDESKTOP_TRANSFER_DIR",
          "TDESKTOP_AUTOSTART", "TDESKTOP_EXECUTABLE", "TDESKTOP_WORKDIR", "TDESKTOP_ARGS_JSON")


class ConfigurationError(ValueError):
    pass


def config_path():
    override = os.getenv("TDESKTOP_CONFIG_FILE")
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            raise ConfigurationError("TDESKTOP_CONFIG_FILE must be an absolute path")
        return path
    return Path(os.getenv("LOCALAPPDATA", str(Path.home() / ".config"))) / "TGAccMCP" / "config.json"


def defaults():
    values = {name: os.getenv(name, "") for name in FIELDS}
    values["TDESKTOP_BASE_URL"] = values["TDESKTOP_BASE_URL"] or "http://127.0.0.1:17655"
    values["TDESKTOP_AUTOSTART"] = values["TDESKTOP_AUTOSTART"] or "0"
    values["TDESKTOP_ARGS_JSON"] = values["TDESKTOP_ARGS_JSON"] or "[]"
    return values


def protect_token(data, *, decrypt=False):
    """Windows DPAPI, bound to the current Windows user. No plaintext fallback."""
    if os.name != "nt":
        raise ConfigurationError("Saving credentials in the setup window currently requires Windows")
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    result = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob), ctypes.c_void_p,
                   ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    fn.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    try:
        if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
            raise ConfigurationError("Windows could not protect or read the saved credential; re-enter it in initialize_config")
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(buffer, 0, len(buffer))
        if result.data:
            ctypes.memset(result.data, 0, result.size)
            kernel.LocalFree(result.data)


def load_settings():
    values = defaults()
    try:
        path = config_path()
        if not path.exists():
            return values
        if path.stat().st_size > 65536:
            raise ConfigurationError("Configuration file is too large; use initialize_config to replace it")
        saved = json.loads(path.read_text("utf-8"))
        if not isinstance(saved, dict) or saved.get("version") != 1:
            raise ConfigurationError("Unsupported configuration file; use initialize_config to replace it")
        for name in FIELDS:
            if name in saved:
                if not isinstance(saved[name], str) or name == "TDESKTOP_AUTH_TOKEN":
                    raise ConfigurationError("Invalid configuration fields; use initialize_config to replace them")
                values[name] = saved[name]
        if "token_dpapi" in saved:
            values["TDESKTOP_AUTH_TOKEN"] = protect_token(base64.b64decode(saved["token_dpapi"], validate=True), decrypt=True).decode("utf-8")
        return values
    except ConfigurationError:
        raise
    except (OSError, ValueError, TypeError):
        raise ConfigurationError("Cannot read the configuration file; open initialize_config to repair it") from None


def validate_connection(values):
    base = values["TDESKTOP_BASE_URL"].strip().rstrip("/")
    try:
        url = urlsplit(base)
        port = url.port
        if (url.scheme not in ("https", "http") or not url.hostname or url.username or url.password
                or url.query or url.fragment or url.path or port == 0):
            raise ValueError()
    except ValueError:
        raise ConfigurationError("Invalid TDESKTOP_BASE_URL; use an HTTP(S) host and port without a path") from None
    local = url.hostname in ("127.0.0.1", "::1", "localhost")
    if not local and url.scheme != "https":
        raise ConfigurationError("A remote desktop endpoint requires HTTPS")
    token = values["TDESKTOP_AUTH_TOKEN"]
    if not token.strip() or any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise ConfigurationError("TDESKTOP_AUTH_TOKEN is missing or invalid; open initialize_config")
    return base, local


def launch_arguments(values):
    exe = Path(values["TDESKTOP_EXECUTABLE"])
    workdir = Path(values["TDESKTOP_WORKDIR"])
    if not values["TDESKTOP_EXECUTABLE"] or not exe.is_absolute() or not exe.is_file():
        raise ConfigurationError("Choose an existing absolute TDESKTOP_EXECUTABLE in initialize_config")
    if not values["TDESKTOP_WORKDIR"] or not workdir.is_absolute() or not workdir.is_dir():
        raise ConfigurationError("Choose an existing absolute TDESKTOP_WORKDIR in initialize_config")
    try:
        args = json.loads(values["TDESKTOP_ARGS_JSON"])
    except ValueError:
        raise ConfigurationError("TDESKTOP_ARGS_JSON must be a JSON array of strings") from None
    if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
        raise ConfigurationError("TDESKTOP_ARGS_JSON must be a JSON array of strings")
    if any(item.lower() == "-workdir" or item.lower().startswith("-workdir=") for item in args):
        raise ConfigurationError("Set TDESKTOP_WORKDIR instead of adding -workdir to TDESKTOP_ARGS_JSON")
    return [str(exe), "-workdir", str(workdir), *args]


def validate_settings(values, *, create_transfer=False):
    base, local = validate_connection(values)
    if values["TDESKTOP_AUTOSTART"] not in ("0", "1"):
        raise ConfigurationError("TDESKTOP_AUTOSTART must be 0 or 1")
    if values["TDESKTOP_AUTOSTART"] == "1":
        if not local:
            raise ConfigurationError("Automatic startup requires a localhost REST address")
        launch_arguments(values)
    transfer = values["TDESKTOP_TRANSFER_DIR"]
    if transfer:
        root = Path(transfer)
        if not root.is_absolute():
            raise ConfigurationError("TDESKTOP_TRANSFER_DIR must be absolute")
        if create_transfer:
            root.mkdir(parents=True, exist_ok=True)
        if not root.is_dir():
            raise ConfigurationError("TDESKTOP_TRANSFER_DIR must be an existing directory")
    return base


def save_settings(values):
    """Atomically publish settings; an invalid/cancelled form leaves the old file intact."""
    values = {name: values.get(name, "") for name in FIELDS}
    validate_settings(values, create_transfer=True)
    saved = {name: value for name, value in values.items() if name != "TDESKTOP_AUTH_TOKEN"}
    saved["version"] = 1
    saved["token_dpapi"] = base64.b64encode(protect_token(values["TDESKTOP_AUTH_TOKEN"].encode())).decode("ascii")
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".config-", delete=False) as output:
            temporary = Path(output.name)
            json.dump(saved, output, ensure_ascii=False, indent=2)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def probe_connection(values):
    """Read-only probe with a short timeout; it never starts the desktop."""
    base, _ = validate_connection(values)
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None
    request = Request(base + "/mtp/accounts", headers={"Authorization": "Bearer " + values["TDESKTOP_AUTH_TOKEN"]})
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=5) as response:
            value = json.load(response)
        if not isinstance(value, dict) or value.get("ok") is not True or not isinstance(value.get("accounts"), list):
            return "接口响应不兼容，请确认运行的是支持 REST 的 Telegram 客户端。"
        count = sum(bool(row.get("authorized")) for row in value["accounts"] if isinstance(row, dict))
        return f"连接成功，已授权账号：{count}。" if count else "连接成功，尚无已授权账号，请在 Telegram 登录。"
    except HTTPError as error:
        code = error.code
        error.close()
        return "令牌被拒绝，请核对 Telegram REST 设置。" if code in (401, 403) else f"桌面返回 HTTP {code}，请检查 REST 服务。"
    except (URLError, OSError):
        return "无法连接，请启动 Telegram、开启 REST，并核对地址和端口。"
    except (ValueError, TypeError):
        return "返回内容不是有效的 REST JSON，请检查客户端版本及端口。"


class SetupProcess:
    """One nonblocking setup subprocess per MCP instance."""
    def __init__(self):
        self.child = None

    def status(self):
        if self.child is None:
            return "not_opened"
        code = self.child.poll()
        return "open" if code is None else {0: "saved", 2: "cancelled", 3: "tk_unavailable"}.get(code, "failed")

    def open(self):
        if self.status() == "open":
            return "already_open"
        env = os.environ.copy()
        env["TDESKTOP_CONFIG_FILE"] = str(config_path())
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        self.child = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--gui"],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      env=env, **options)
        return "opened"

    def close(self):
        if self.child is not None and self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait(timeout=3)


class ConfigWindow:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk
        self.root = root
        self.result = 2
        self.events = queue.Queue()
        self.testing = False
        self.status = tk.StringVar(value="测试连接只做读取；保存不会启动 Telegram。")
        try:
            initial = load_settings()
        except ConfigurationError:
            initial = defaults()
            self.status.set("旧配置无法读取，填写后保存可修复。")
        if not initial["TDESKTOP_TRANSFER_DIR"]:
            initial["TDESKTOP_TRANSFER_DIR"] = str(config_path().parent / "transfers")
        self.values = {name: tk.StringVar(value=value) for name, value in initial.items()}
        self.autostart = tk.BooleanVar(value=initial["TDESKTOP_AUTOSTART"] == "1")
        root.title("TGAccMCP · 初始化配置")
        root.minsize(700, 490)
        root.protocol("WM_DELETE_WINDOW", self.cancel)
        box = ttk.Frame(root, padding=20)
        box.grid(sticky="nsew")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        box.columnconfigure(1, weight=1)
        ttk.Label(box, text="连接你的 Telegram Desktop", font=("Microsoft YaHei UI", 15, "bold")).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 14))
        self.entries = {}
        self.browse_buttons = {}
        for row, (name, title, kind) in enumerate((
            ("TDESKTOP_BASE_URL", "REST 地址", None),
            ("TDESKTOP_AUTH_TOKEN", "Bearer 令牌", "secret"),
            ("TDESKTOP_TRANSFER_DIR", "文件传输目录", "directory"),
        ), 1):
            self.add_field(box, row, name, title, kind)
        ttk.Checkbutton(box, text="由 MCP 启动 Telegram（仅在本机端口拒绝连接时）", variable=self.autostart,
                        command=self.toggle_start).grid(row=4, column=0, columnspan=3, sticky="w", pady=(18, 8))
        self.add_field(box, 5, "TDESKTOP_EXECUTABLE", "Telegram EXE", "file")
        self.add_field(box, 6, "TDESKTOP_WORKDIR", "工作目录", "directory")
        self.tdata_status = tk.StringVar()
        ttk.Label(box, textvariable=self.tdata_status, wraplength=640).grid(row=7, column=1, columnspan=2, sticky="w", pady=(0, 8))
        self.add_field(box, 8, "TDESKTOP_ARGS_JSON", "额外参数（JSON）", None)
        ttk.Label(box, text="选择或修改 EXE 后，工作目录自动设为其所在目录；可再手动修改。",
                  wraplength=650).grid(row=9, column=0, columnspan=3, sticky="w")
        ttk.Label(box, text="保存的设置优先于环境变量；令牌使用当前 Windows 用户加密。\n空的传输目录表示停用文件传输；指定的新目录会在保存时创建。",
                  wraplength=650).grid(row=10, column=0, columnspan=3, sticky="w", pady=(12, 8))
        ttk.Label(box, textvariable=self.status, wraplength=650, foreground="#245c96").grid(row=11, column=0, columnspan=3, sticky="w", pady=8)
        buttons = ttk.Frame(box)
        buttons.grid(row=12, column=0, columnspan=3, sticky="e", pady=(8, 0))
        self.test_button = ttk.Button(buttons, text="测试连接", command=self.test_connection)
        self.test_button.pack(side="left", padx=5)
        ttk.Button(buttons, text="取消", command=self.cancel).pack(side="left", padx=5)
        self.save_button = ttk.Button(buttons, text="保存并关闭", command=self.save)
        self.save_button.pack(side="left", padx=5)
        self.values["TDESKTOP_EXECUTABLE"].trace_add("write", self.exe_changed)
        self.values["TDESKTOP_WORKDIR"].trace_add("write", self.update_tdata)
        self.toggle_start()
        self.update_tdata()
        self.entries["TDESKTOP_AUTH_TOKEN"].focus_set()
        root.after(100, self.poll)

    def add_field(self, box, row, name, title, kind):
        from tkinter import ttk
        ttk.Label(box, text=title).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=7)
        entry = ttk.Entry(box, textvariable=self.values[name], width=55, show="●" if kind == "secret" else "")
        entry.grid(row=row, column=1, sticky="ew", pady=7)
        self.entries[name] = entry
        if kind in ("file", "directory"):
            button = ttk.Button(box, text="浏览…", command=lambda: self.browse(name, kind))
            button.grid(row=row, column=2, padx=(8, 0))
            self.browse_buttons[name] = button

    def browse(self, name, kind):
        from tkinter import filedialog
        if kind == "file":
            path = filedialog.askopenfilename(parent=self.root, title="选择 Telegram 客户端", filetypes=[("Windows 程序", "*.exe"), ("全部文件", "*.*")])
        else:
            path = filedialog.askdirectory(parent=self.root, title="选择目录", mustexist=True)
        if path:
            self.values[name].set(path)

    def exe_changed(self, *_):
        value = self.values["TDESKTOP_EXECUTABLE"].get().strip()
        self.values["TDESKTOP_WORKDIR"].set(str(Path(value).parent) if value else "")

    def update_tdata(self, *_):
        value = self.values["TDESKTOP_WORKDIR"].get().strip()
        if not value:
            text = "启用自动启动时，需要选择工作目录。"
        else:
            found = (Path(value) / "tdata").is_dir()
            text = "已找到工作目录下的 tdata。" if found else "未找到 tdata；请核对目录，首次启动可能需要登录。"
        self.tdata_status.set(text)

    def toggle_start(self):
        state = "normal" if self.autostart.get() else "disabled"
        for name in ("TDESKTOP_EXECUTABLE", "TDESKTOP_WORKDIR"):
            self.entries[name].configure(state=state)
            self.browse_buttons[name].configure(state=state)
        self.entries["TDESKTOP_ARGS_JSON"].configure(state=state)

    def snapshot(self):
        values = {name: variable.get().strip() for name, variable in self.values.items()}
        values["TDESKTOP_AUTOSTART"] = "1" if self.autostart.get() else "0"
        return values

    def test_connection(self):
        if self.testing:
            return
        values = self.snapshot()
        try:
            validate_connection(values)
        except ConfigurationError as error:
            self.status.set(str(error))
            return
        self.testing = True
        self.test_button.configure(state="disabled")
        self.status.set("正在测试连接…")
        def work():
            try:
                message = probe_connection(values)
            except Exception:
                message = "连接检查失败，请核对配置后重试。"
            self.events.put(message)
        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        try:
            self.status.set(self.events.get_nowait())
            self.testing = False
            self.test_button.configure(state="normal")
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def save(self):
        try:
            save_settings(self.snapshot())
        except ConfigurationError as error:
            self.status.set("请检查配置：" + str(error))
            return
        except OSError:
            self.status.set("保存失败：请检查地址、令牌、EXE/工作目录和目录写入权限。")
            return
        self.result = 0
        self.root.destroy()

    def cancel(self):
        self.result = 2
        self.root.destroy()


def main():
    try:
        import tkinter as tk
        root = tk.Tk()
    except (ImportError, RuntimeError):
        return 3
    except Exception:
        return 3
    try:
        window = ConfigWindow(root)
        root.mainloop()
        return window.result
    except Exception:
        root.destroy()
        return 4


if __name__ == "__main__":
    if sys.argv[1:] != ["--gui"]:
        raise SystemExit("Run with --gui to open local configuration")
    raise SystemExit(main())
