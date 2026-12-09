"""Read Windows owners and access lists in tests of private storage."""

import ctypes
import os


def _native():
    from ctypes import wintypes as w

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.GetNamedSecurityInfoW.argtypes = [
        w.LPCWSTR, ctypes.c_int, w.DWORD, *[ctypes.c_void_p] * 4, ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi.GetNamedSecurityInfoW.restype = w.DWORD
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        w.LPCWSTR, w.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = w.BOOL
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, w.DWORD, w.DWORD, ctypes.POINTER(w.LPWSTR), ctypes.c_void_p,
    ]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = w.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    return advapi, kernel


def _owner_and_access_text(advapi, kernel, descriptor) -> str:
    from ctypes import wintypes as w

    text = w.LPWSTR()
    if not advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
        descriptor, 1, 0x5, ctypes.byref(text), None,
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return text.value
    finally:
        kernel.LocalFree(text)


def owner_and_access(path) -> str:
    """Return the owner and DACL of a file or directory as SDDL."""
    advapi, kernel = _native()
    descriptor = ctypes.c_void_p()
    result = advapi.GetNamedSecurityInfoW(
        os.fspath(path), 1, 0x5, None, None, None, None, ctypes.byref(descriptor),
    )
    if result:
        raise ctypes.WinError(result)
    try:
        return _owner_and_access_text(advapi, kernel, descriptor)
    finally:
        kernel.LocalFree(descriptor)


def private_to(sid: str, *, directory: bool) -> str:
    """Return, as Windows renders it, an owner and protected DACL for the user, SYSTEM and Administrators."""
    flags = "OICI" if directory else ""
    advapi, kernel = _native()
    descriptor = ctypes.c_void_p()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f"O:{sid}D:P(A;{flags};FA;;;{sid})(A;{flags};FA;;;SY)(A;{flags};FA;;;BA)",
        1, ctypes.byref(descriptor), None,
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return _owner_and_access_text(advapi, kernel, descriptor)
    finally:
        kernel.LocalFree(descriptor)
