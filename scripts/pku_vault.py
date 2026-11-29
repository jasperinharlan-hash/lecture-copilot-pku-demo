# -*- coding: utf-8 -*-
"""
pku_vault.py - Windows DPAPI Encrypted Credential & Session Cookie Vault.

Uses Windows CryptProtectData / CryptUnprotectData (bound to the current
Windows user account) so student credentials and session cookies are never
written in plaintext or printed to stdout/stderr.
"""

import argparse
import ctypes
from ctypes import wintypes
import getpass
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# Ensure UTF-8 output on Windows consoles
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

VAULT_PATH = Path.home() / ".pku_vault.dpapi"
SESSION_PATH = Path.home() / ".pku_session.dpapi"
CRYPTPROTECT_UI_FORBIDDEN = 0x01


class DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


if sys.platform == "win32":
    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL

    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL

    _kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    _kernel32.LocalFree.restype = wintypes.HLOCAL


def dpapi_encrypt(raw: bytes, description: str = "PKU-Vault") -> bytes:
    """Encrypt raw bytes using Windows DPAPI (current user scope)."""
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI is only supported on win32.")
    if not raw:
        raise ValueError("Cannot encrypt empty payload.")

    buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = DATA_BLOB(len(raw), buf)
    out_blob = DATA_BLOB()

    ok = _crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        description,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            _kernel32.LocalFree(out_blob.pbData)


def dpapi_decrypt(blob: bytes) -> bytes:
    """Decrypt bytes previously protected by dpapi_encrypt."""
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI is only supported on win32.")
    if not blob:
        raise ValueError("Empty encrypted blob.")

    buf = ctypes.create_string_buffer(blob, len(blob))
    in_blob = DATA_BLOB(len(blob), buf)
    out_blob = DATA_BLOB()
    desc_ptr = wintypes.LPWSTR()

    ok = _crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        ctypes.byref(desc_ptr),
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if desc_ptr:
            _kernel32.LocalFree(desc_ptr)
        if out_blob.pbData:
            _kernel32.LocalFree(out_blob.pbData)


def save_credentials(username: str, password: str, path: Path = VAULT_PATH) -> None:
    """Encrypt and persist PKU IAAA username & password via Windows DPAPI."""
    u = username.strip()
    if not u or not password:
        raise ValueError("学号与密码均不能为空。")
    payload = json.dumps({"username": u, "password": password}, ensure_ascii=False).encode("utf-8")
    encrypted = dpapi_encrypt(payload, description="PKU-IAAA-Credentials")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encrypted)


def load_credentials(path: Path = VAULT_PATH) -> Optional[Tuple[str, str]]:
    """Decrypt and return (username, password), or None if not configured."""
    if not path.exists():
        return None
    raw = dpapi_decrypt(path.read_bytes())
    data = json.loads(raw.decode("utf-8"))
    u = str(data.get("username", "")).strip()
    p = str(data.get("password", ""))
    if not u or not p:
        return None
    return u, p


def save_session_cookies(cookies: List[Dict], path: Path = SESSION_PATH) -> None:
    """Encrypt and persist Selenium/Requests session cookies via Windows DPAPI."""
    payload = json.dumps(cookies, ensure_ascii=False).encode("utf-8")
    encrypted = dpapi_encrypt(payload, description="PKU-Session-Cookies")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encrypted)


def load_session_cookies(path: Path = SESSION_PATH) -> Optional[List[Dict]]:
    """Decrypt and return cached session cookies, or None if unavailable."""
    if not path.exists():
        return None
    try:
        raw = dpapi_decrypt(path.read_bytes())
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, list) else None
    except Exception:
        return None


def clear_vault(
    clear_creds: bool = True,
    clear_session: bool = True,
    vault_path: Path = VAULT_PATH,
    session_path: Path = SESSION_PATH,
) -> None:
    """Delete encrypted vault and/or session cookie files."""
    if clear_creds and vault_path.exists():
        vault_path.unlink()
    if clear_session and session_path.exists():
        session_path.unlink()


def run_gui_setup(vault_path: Path = VAULT_PATH) -> bool:
    """Show a topmost one-time masked Tkinter popup to save DPAPI credentials."""
    import tkinter as tk
    from tkinter import messagebox

    saved_flag = {"ok": False}

    root = tk.Tk()
    root.title("北大教学网本地加密密码本（仅需配置一次）")
    root.resizable(False, False)
    root.attributes("-topmost", True)

    win_w, win_h = 460, 270
    screen_w = root.winfo_screenwidth()
    screen_h = root.winfo_screenheight()
    pos_x = max(0, (screen_w - win_w) // 2)
    pos_y = max(0, (screen_h - win_h) // 2)
    root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")

    frame = tk.Frame(root, padx=22, pady=18)
    frame.pack(fill=tk.BOTH, expand=True)

    info_text = (
        "凭据将通过 Windows DPAPI 本机账户加密保存至：\n"
        f"{vault_path}\n"
        "全程不落盘明文，不回显终端，也不会发送到对话中。"
    )
    tk.Label(
        frame,
        text=info_text,
        justify=tk.LEFT,
        fg="#2b4c7e",
        font=("Microsoft YaHei UI", 9),
    ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 14))

    tk.Label(frame, text="北大学号：", font=("Microsoft YaHei UI", 10)).grid(
        row=1, column=0, sticky="e", pady=6
    )
    user_var = tk.StringVar()
    user_entry = tk.Entry(frame, textvariable=user_var, width=30, font=("Microsoft YaHei UI", 10))
    user_entry.grid(row=1, column=1, sticky="w", pady=6)

    tk.Label(frame, text="IAAA 密码：", font=("Microsoft YaHei UI", 10)).grid(
        row=2, column=0, sticky="e", pady=6
    )
    pass_var = tk.StringVar()
    pass_entry = tk.Entry(frame, textvariable=pass_var, show="●", width=30, font=("Microsoft YaHei UI", 10))
    pass_entry.grid(row=2, column=1, sticky="w", pady=6)

    def on_save(_event=None):
        u = user_var.get().strip()
        p = pass_var.get()
        if not u or not p:
            messagebox.showwarning("提示", "请完整输入学号与 IAAA 密码。", parent=root)
            return
        try:
            save_credentials(u, p, path=vault_path)
            saved_flag["ok"] = True
            root.destroy()
        except Exception as exc:
            messagebox.showerror("保存失败", f"DPAPI 加密保存失败：{exc}", parent=root)

    def on_cancel():
        saved_flag["ok"] = False
        root.destroy()

    btn_frame = tk.Frame(frame)
    btn_frame.grid(row=3, column=0, columnspan=2, pady=(18, 0))

    save_btn = tk.Button(
        btn_frame,
        text="加密保存",
        command=on_save,
        width=12,
        bg="#1f6feb",
        fg="white",
        font=("Microsoft YaHei UI", 10, "bold"),
    )
    save_btn.pack(side=tk.LEFT, padx=10)

    cancel_btn = tk.Button(
        btn_frame,
        text="取消",
        command=on_cancel,
        width=10,
        font=("Microsoft YaHei UI", 10),
    )
    cancel_btn.pack(side=tk.LEFT, padx=10)

    root.protocol("WM_DELETE_WINDOW", on_cancel)
    root.bind("<Return>", on_save)
    root.update_idletasks()
    root.deiconify()
    root.lift()
    root.focus_force()
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
    user_entry.focus_set()
    root.mainloop()

    if saved_flag["ok"]:
        print("[Vault] 凭据已通过 Windows DPAPI 加密保存（未输出任何明文）。", flush=True)
    else:
        print("[Vault] 已取消配置。", flush=True)
    return saved_flag["ok"]


def run_cli_setup(vault_path: Path = VAULT_PATH) -> bool:
    """Interactive terminal fallback to save DPAPI credentials without echo."""
    print("凭据将通过 Windows DPAPI 本机账户加密保存，全程不落盘明文。")
    username = input("北大学号: ").strip()
    password = getpass.getpass("IAAA 密码 (输入时不显示): ")
    if not username or not password:
        print("[Vault] 学号或密码为空，已取消。")
        return False
    save_credentials(username, password, path=vault_path)
    print("[Vault] 凭据已通过 Windows DPAPI 加密保存（未输出任何明文）。", flush=True)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Windows DPAPI Encrypted Vault for PKU IAAA")
    parser.add_argument("--setup", action="store_true", help="Open one-time masked GUI credential setup")
    parser.add_argument("--cli", action="store_true", help="Interactive terminal fallback credential setup")
    parser.add_argument("--status", action="store_true", help="Print vault & session existence status")
    parser.add_argument("--clear", action="store_true", help="Clear both encrypted credentials and session")
    parser.add_argument("--clear-session", action="store_true", help="Clear cached encrypted session cookies only")
    args = parser.parse_args()

    if args.setup:
        ok = run_gui_setup()
        sys.exit(0 if ok else 2)
    elif args.cli:
        ok = run_cli_setup()
        sys.exit(0 if ok else 2)
    elif args.clear:
        clear_vault(clear_creds=True, clear_session=True)
        print("[Vault] 已清除加密凭据与 Session 缓存。")
    elif args.clear_session:
        clear_vault(clear_creds=False, clear_session=True)
        print("[Vault] 已清除 Session 缓存。")
    elif args.status:
        status = {
            "vault_exists": VAULT_PATH.exists(),
            "vault_path": str(VAULT_PATH),
            "session_exists": SESSION_PATH.exists(),
            "session_path": str(SESSION_PATH),
        }
        print(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
