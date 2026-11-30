"""Owned child TEMP/TMP; inherited values stay in memory and never enter receipts."""

import ctypes as C
from copy import deepcopy
from functools import cmp_to_key
from pathlib import Path
import re

UNICODE_ENVIRONMENT = 0x00000400
POLICY = "inherit-except-owned-temp-v1"


def _key(entry):
    separator = entry.find("=", 1 if entry.startswith("=") else 0)
    if separator <= 0 or "\0" in entry:
        raise ValueError("invalid inherited environment entry")
    return entry[:separator]


def _apis(k32):
    for name, args, result in (
        ("GetEnvironmentStringsW", (), C.c_void_p),
        ("FreeEnvironmentStringsW", (C.c_void_p,), C.c_int),
        ("CompareStringOrdinal", (C.c_wchar_p, C.c_int, C.c_wchar_p, C.c_int, C.c_int), C.c_int),
    ):
        function = getattr(k32, name)
        function.argtypes, function.restype = args, result


def inherited_entries(k32):
    """Copy the Windows snapshot, including hidden drive-current-directory entries."""
    _apis(k32)
    address = k32.GetEnvironmentStringsW()
    if not address:
        raise C.WinError(C.get_last_error())
    try:
        entries, offset = [], 0
        while True:
            entry = C.wstring_at(address + offset)
            if not entry:
                return entries
            _key(entry)
            entries.append(entry)
            offset += len(entry.encode("utf-16-le", errors="surrogatepass")) + 2
    finally:
        if not k32.FreeEnvironmentStringsW(address):
            raise C.WinError(C.get_last_error())


def encode(k32, entries, temp):
    """A sorted mutable UTF-16 block, terminated by two WCHAR NULs."""
    if not isinstance(temp, str) or not temp or "\0" in temp:
        raise ValueError("invalid owned temporary path")
    values = [entry for entry in entries if _key(entry).upper() not in {"TEMP", "TMP"}]
    values += ["TEMP=" + temp, "TMP=" + temp]

    def compare(left, right):
        result = k32.CompareStringOrdinal(_key(left), -1, _key(right), -1, 1)
        if not result:
            raise C.WinError(C.get_last_error())
        return result - 2

    values.sort(key=cmp_to_key(compare))
    raw = ("\0".join(values) + "\0\0").encode("utf-16-le", errors="surrogatepass")
    return (C.c_uint16 * (len(raw) // 2)).from_buffer_copy(raw)


def validate_receipt(receipt, userdata, attempt):
    """Optional launch metadata; historical records need no invented environment."""
    path = str(Path(userdata["root"]) / ("temp_" + attempt))
    if (not isinstance(receipt, dict)
            or set(receipt) != {"v", "policy", "state", "owner", "temporary_directory", "overrides", "encoding", "creation_flag"}
            or receipt["v"] != 1 or receipt["policy"] != POLICY
            or receipt["state"] not in {"PLANNED", "READY"}
            or receipt["owner"] != {"userdata": userdata, "attempt": attempt}
            or receipt["overrides"] != {"TEMP": path, "TMP": path}
            or receipt["encoding"] != "UTF-16LE" or receipt["creation_flag"] != UNICODE_ENVIRONMENT):
        raise ValueError("invalid owned child environment receipt")
    directory = receipt["temporary_directory"]
    if not isinstance(directory, dict) or set(directory) != {"path", "identity"} or directory["path"] != path:
        raise ValueError("invalid owned child temporary directory")
    identity = directory["identity"]
    if receipt["state"] == "PLANNED":
        if identity is not None:
            raise ValueError("unallocated child temporary directory has an identity")
    elif (not isinstance(identity, list) or len(identity) != 2
          or any(type(value) is not int or value < 0 for value in identity) or identity[1] == 0):
        raise ValueError("allocated child temporary directory lacks an identity")


class Prepared:
    def __init__(self, buffer, receipt):
        self.buffer, self.receipt = buffer, deepcopy(receipt)

    @property
    def pointer(self):
        return C.cast(self.buffer, C.c_void_p)

    def verify(self):
        from bootstrap import directory_identity
        owner = self.receipt["owner"]["userdata"]
        directory = self.receipt["temporary_directory"]
        if (directory_identity(Path(owner["root"])) != owner["identity"]
                or directory_identity(Path(directory["path"])) != directory["identity"]):
            raise ValueError("owned child temporary directory or parent changed")


def prepare(k32, userdata, attempt, persist):
    """Persist intent before allocating; never reuse an old attempt's temp leaf."""
    from bootstrap import directory_identity
    root = Path(userdata["root"])
    if (not callable(persist) or not re.fullmatch(r"ck3rt_[0-9a-f]{32}", attempt)
            or root.drive.casefold() != "d:" or directory_identity(root) != userdata["identity"]):
        raise ValueError("original D-drive child environment owner required")
    temp = root / ("temp_" + attempt)
    buffer = encode(k32, inherited_entries(k32), str(temp))
    receipt = {"v": 1, "policy": POLICY, "state": "PLANNED",
               "owner": {"userdata": deepcopy(userdata), "attempt": attempt},
               "temporary_directory": {"path": str(temp), "identity": None},
               "overrides": {"TEMP": str(temp), "TMP": str(temp)},
               "encoding": "UTF-16LE", "creation_flag": UNICODE_ENVIRONMENT}
    validate_receipt(receipt, userdata, attempt)
    persist(deepcopy(receipt))
    if directory_identity(root) != userdata["identity"]:
        raise ValueError("child temporary parent changed before allocation")
    temp.mkdir()  # Exclusive: an existing leaf is never reused or cleared.
    receipt["temporary_directory"]["identity"] = directory_identity(temp)
    receipt["state"] = "READY"
    prepared = Prepared(buffer, receipt)
    prepared.verify()
    persist(deepcopy(receipt))
    return prepared
