"""Current-Windows-user API key protection. Never expose this through HTTP."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path

KEY_FILE = Path(__file__).resolve().parent.parent / ".deepseek.dpapi"


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_byte))]


def _crypt(data, protect):
    if os.name != "nt":
        raise ValueError("本地密钥保护需要 Windows")
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    target = Blob()
    api = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not api(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ValueError("无法读取当前 Windows 账户的受保护密钥")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.windll.kernel32.LocalFree(target.data)


def save_key(key):
    KEY_FILE.write_bytes(_crypt(key.strip().encode("utf-8"), True))


def load_key():
    return _crypt(KEY_FILE.read_bytes(), False).decode("utf-8") if KEY_FILE.is_file() else ""
