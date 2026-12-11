# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Create new private files and directories owned by the current user.

Windows makes the token's default owner, the Administrators group in an elevated
session, the owner of a new file or directory. These helpers name the current
user as owner and give access only to that user, SYSTEM and Administrators when
the node is created. The isolated asset worker loads this module by path, so it
uses only the standard library.
"""

from __future__ import annotations

import ctypes
import os
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

_GENERIC_ACCESS = {os.O_WRONLY: 0x40000000, os.O_RDWR: 0xC0000000}
_INVALID_HANDLES = {None, ctypes.c_void_p(-1).value}


@lru_cache(maxsize=1)
def _native():
    """Load native declarations only on Windows."""
    from ctypes import wintypes as w

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    void = ctypes.c_void_p
    pointer = ctypes.POINTER
    declarations = (
        (advapi.OpenProcessToken, [w.HANDLE, w.DWORD, pointer(w.HANDLE)], w.BOOL),
        (advapi.GetTokenInformation, [w.HANDLE, ctypes.c_int, void, w.DWORD, pointer(w.DWORD)], w.BOOL),
        (advapi.ConvertSidToStringSidW, [void, pointer(w.LPWSTR)], w.BOOL),
        (advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW,
         [w.LPCWSTR, w.DWORD, pointer(void), pointer(w.DWORD)], w.BOOL),
        (kernel.GetCurrentProcess, [], w.HANDLE),
        (kernel.CloseHandle, [w.HANDLE], w.BOOL),
        (kernel.LocalFree, [void], void),
        (kernel.CreateDirectoryW, [w.LPCWSTR, void], w.BOOL),
        (kernel.CreateFileW, [w.LPCWSTR, w.DWORD, w.DWORD, void, w.DWORD, w.DWORD, w.HANDLE], w.HANDLE),
    )
    for function, arguments, result in declarations:
        function.argtypes = arguments
        function.restype = result
    return advapi, kernel


def _failure(path: str | os.PathLike[str] | None = None) -> OSError:
    code = ctypes.get_last_error()
    return OSError(None, ctypes.FormatError(code), None if path is None else os.fspath(path), code)


@lru_cache(maxsize=1)
def current_sid() -> str:
    """Return the security identifier of the user this process runs as."""
    from ctypes import wintypes as w

    advapi, kernel = _native()
    token = w.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise _failure()
    try:
        size = w.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if not 0 < size.value <= 65536:
            raise OSError("Site Ops could not read the current user's identity.")
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)):
            raise _failure()
        text = w.LPWSTR()
        if not advapi.ConvertSidToStringSidW(
            ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.byref(text),
        ):
            raise _failure()
        try:
            return text.value
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.CloseHandle(token)


@contextmanager
def _private_attributes(*, directory: bool) -> Iterator[object]:
    """Yield attributes naming the current user as owner, with access only for it, SYSTEM and Administrators."""
    from ctypes import wintypes as w

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", w.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", w.BOOL)]

    advapi, kernel = _native()
    sid = current_sid()
    flags = "OICI" if directory else ""
    descriptor = ctypes.c_void_p()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f"O:{sid}D:P(A;{flags};FA;;;{sid})(A;{flags};FA;;;SY)(A;{flags};FA;;;BA)",
        1, ctypes.byref(descriptor), None,
    ):
        raise _failure()
    try:
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        yield ctypes.byref(attributes)
    finally:
        kernel.LocalFree(descriptor)


def create_directory(path: str | os.PathLike[str]) -> None:
    """Create one new directory: mode 0o700 on POSIX, or owned by the current user on Windows."""
    if os.name != "nt":
        os.mkdir(path, 0o700)
        return
    _, kernel = _native()
    created = False
    try:
        with _private_attributes(directory=True) as attributes:
            if not kernel.CreateDirectoryW(os.fspath(path), attributes):
                raise _failure(path)
            created = True
    except BaseException:
        # A failure after creation, such as an interrupt, removes the empty directory this call made.
        if created:
            try:
                os.rmdir(path)
            except OSError:
                pass
        raise


def create_file(path: str | os.PathLike[str], access: int) -> int:
    """Create one new file and return a binary descriptor open for `os.O_WRONLY` or `os.O_RDWR`.

    An existing file or link fails with FileExistsError. On Windows an existing
    directory or junction, even one whose target is gone, fails with
    PermissionError instead, as `os.open` does there. A failure after creation
    closes and removes the new file. POSIX creates mode 0o600. Windows names
    the current user as owner.
    """
    if access not in _GENERIC_ACCESS:
        raise ValueError("A private file opens for os.O_WRONLY or os.O_RDWR access.")
    if os.name != "nt":
        return os.open(path, access | os.O_CREAT | os.O_EXCL, 0o600)
    import msvcrt

    _, kernel = _native()
    handle = None
    try:
        with _private_attributes(directory=False) as attributes:
            # Share read and write access and refuse an existing name, as os.open does. A final
            # link is opened itself, so a dangling one is refused rather than created through.
            handle = kernel.CreateFileW(
                os.fspath(path), _GENERIC_ACCESS[access], 0x3, attributes, 1, 0x00200080, None,
            )
            if handle in _INVALID_HANDLES:
                raise _failure(path)
        return msvcrt.open_osfhandle(handle, os.O_NOINHERIT)
    except BaseException:
        # Close the handle before removing the file this call created: it refuses deletion while open.
        if handle not in _INVALID_HANDLES:
            kernel.CloseHandle(handle)
            try:
                os.unlink(path)
            except OSError:
                pass
        raise
