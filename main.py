"""Punto di ingresso della dashboard Noise Detection Board."""

import os

from nicegui import ui

from device import Monitor
from web import register_pages


def start_server() -> None:
    register_pages(Monitor())
    ui.run(title="Noise Detection Board", favicon="🎚️", reload=False)


def run_dashboard() -> None:
    if os.name != "nt":
        start_server()
        return

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    create_mutex.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL

    already_exists = 183  # ERROR_ALREADY_EXISTS
    mutex = create_mutex(None, False, r"Local\Gatewers.NoiseDetectionBoard")
    error = ctypes.get_last_error()
    if not mutex:
        raise ctypes.WinError(error)
    try:
        if error == already_exists:
            raise SystemExit("Noise Detection Board è già in esecuzione.")
        start_server()
    finally:
        close_handle(mutex)


if __name__ == "__main__":
    run_dashboard()
