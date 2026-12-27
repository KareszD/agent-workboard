"""Local one-time machine pairing and protected runner-token file.

The pairing code is read from hidden terminal input or explicit stdin, never an
argument, environment variable, URL, log or request replay. The child bearer is
saved only to an explicitly chosen protected file, never printed.
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import json
import os
import re
import sys
import warnings
from pathlib import Path

from . import t3bridge

PairingError = t3bridge.BridgeError
CODE = re.compile(r"awp_[A-Za-z0-9_-]{43}\Z")
TOKEN = re.compile(r"awb_[A-Za-z0-9_-]{43}\Z")
TOKEN_ID = re.compile(r"tok_[a-f0-9]{24}\Z")
MEMBER_ID = re.compile(r"member_[a-f0-9]{32}\Z")
PAIRING_ID = re.compile(r"pair_[a-f0-9]{32}\Z")
PROJECT_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?\Z")
MAX_FILE = 8192


def canonical(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"),
                      allow_nan=False).encode("ascii")


def board_binding(url):
    from boardctl import safe_url, BoardError
    try:
        return hashlib.sha256(safe_url(url).encode("utf-8")).hexdigest()
    except BoardError:
        raise PairingError("Invalid trusted board URL.", exit_code=2) from None


def private_path(value):
    path = t3bridge.state_path(value)
    if os.name != "nt":
        parent = path.parent.stat()
        if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise PairingError("Token directory must be owned by this user and private (0700).", exit_code=2)
    return path


def dpapi(data: bytes, metadata: dict, *, decrypt=False) -> bytes:
    """Windows current-user DPAPI; metadata bound as optional entropy."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    def blob(value):
        buffer = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
        return Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))), buffer

    input_blob, input_buffer = blob(data)
    entropy, entropy_buffer = blob(hashlib.sha256(canonical(metadata)).digest())
    result = Blob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    operation = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    operation.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    try:
        # CRYPTPROTECT_UI_FORBIDDEN: no prompts or machine-wide protection.
        if not operation(ctypes.byref(input_blob), None, ctypes.byref(entropy),
                         None, None, 1, ctypes.byref(result)):
            raise PairingError("Windows user-bound token protection failed.", exit_code=3)
        if not result.pbData or not 1 <= result.cbData <= 4096:
            raise PairingError("Unexpected Windows token protection result.", exit_code=3)
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        ctypes.memset(input_buffer, 0, len(input_buffer))
        ctypes.memset(entropy_buffer, 0, len(entropy_buffer))
        if result.pbData:
            if decrypt and result.cbData <= 4096:
                ctypes.memset(result.pbData, 0, result.cbData)
            kernel32.LocalFree(ctypes.cast(result.pbData, ctypes.c_void_p))


def token_metadata(credential, url):
    return {"schema": 1, "board": board_binding(url), "project": credential["project"],
            "credential_id": credential["id"], "member_id": credential["member_id"],
            "machine_kind": credential["machine_kind"], "machine_label": credential["machine_label"]}


def validate_metadata(value):
    from .runnerclient import safe_label
    if (not isinstance(value, dict) or set(value) != {"schema", "board", "project", "credential_id",
            "member_id", "machine_kind", "machine_label"} or value.get("schema") != 1
            or not t3bridge.DIGEST.fullmatch(value.get("board", ""))
            or not PROJECT_ID.fullmatch(value.get("project", ""))
            or not TOKEN_ID.fullmatch(value.get("credential_id", ""))
            or not MEMBER_ID.fullmatch(value.get("member_id", ""))
            or value.get("machine_kind") not in {"cli", "t3"}):
        raise PairingError("Invalid local runner token metadata.", exit_code=4)
    safe_label(value.get("machine_label"))


def encode_token(token, metadata):
    validate_metadata(metadata)
    if not TOKEN.fullmatch(token):
        raise PairingError("Invalid issued runner token.", exit_code=4)
    if os.name == "nt":
        encoded = base64.b64encode(dpapi(token.encode("ascii"), metadata)).decode("ascii")
        return {"metadata": metadata, "protection": "windows-dpapi-user", "secret": encoded}
    return {"metadata": metadata, "protection": "posix-owner-only", "secret": token}


def load_token_file(value, url, project=None):
    """Return bearer/project to the caller, never stdout. Bind origin/scope."""
    path = private_path(value)
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE:
            raise ValueError
        if os.name != "nt":
            st = path.stat()
            if st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise ValueError
        doc = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict) or set(doc) != {"metadata", "protection", "secret"}:
            raise ValueError
        meta = doc["metadata"]
        validate_metadata(meta)
        if meta["board"] != board_binding(url) or (project is not None and meta["project"] != project):
            raise PairingError("Token file is bound to another board URL or project.", exit_code=4)
        if os.name == "nt" and doc["protection"] == "windows-dpapi-user":
            data = base64.b64decode(doc["secret"], validate=True)
            token = dpapi(data, meta, decrypt=True).decode("ascii")
        elif os.name != "nt" and doc["protection"] == "posix-owner-only":
            token = doc["secret"]
        else:
            raise PairingError("Token file protection does not match this host.", exit_code=4)
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise ValueError
        return token, meta["project"], meta
    except PairingError:
        raise
    except (OSError, ValueError, TypeError, UnicodeError):
        raise PairingError("Token file is missing, invalid or not private; no credential sent.", exit_code=4) from None


def read_code(stdin=False):
    if stdin:
        line = sys.stdin.readline(128)
        if len(line) >= 128:
            raise PairingError("Pairing code has an invalid format.", exit_code=2)
        value = line.strip()
    else:
        if not sys.stdin.isatty():
            raise PairingError("Use a private terminal for hidden input or explicitly supply --code-stdin.", exit_code=2)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                value = getpass.getpass("One-time pairing code (hidden): ").strip()
        except (getpass.GetPassWarning, EOFError):
            raise PairingError("Hidden input is unavailable; use --code-stdin with a secure input source.", exit_code=2) from None
    if not CODE.fullmatch(value):
        raise PairingError("Pairing code has an invalid format.", exit_code=2)
    return value


def validate_receipt(value, url):
    if not isinstance(value, dict):
        raise PairingError("Pairing response uncertain; inspect account credentials.", exit_code=4)
    credential = value.get("credential")
    pairing = value.get("pairing")
    if (not isinstance(credential, dict) or not isinstance(pairing, dict)
            or credential.get("role") != "agent" or credential.get("kind") != "runner"
            or credential.get("revoked_at") is not None
            or not isinstance(credential.get("token"), str) or not TOKEN.fullmatch(credential["token"])
            or not isinstance(pairing.get("id"), str) or not PAIRING_ID.fullmatch(pairing["id"])
            or pairing.get("status") != "consumed" or pairing.get("child_id") != credential.get("id")
            or pairing.get("member_id") != credential.get("member_id")
            or pairing.get("label") != credential.get("machine_label")
            or pairing.get("kind") != credential.get("machine_kind")):
        raise PairingError("Pairing receipt is invalid; inspect account credentials before generating a new code.", exit_code=4)
    try:
        metadata = token_metadata(credential, url)
        validate_metadata(metadata)
    except (KeyError, TypeError, ValueError, PairingError):
        raise PairingError("Issued credential metadata is invalid; inspect account credentials.", exit_code=4) from None
    return credential["token"], metadata


def redeem(args):
    from boardctl import Client, BoardError
    if args.request_id or args.runner_state:
        raise PairingError("Pairing redemption uses a one-time code, not a replay ID or runner state.", exit_code=2)
    # Validate trusted origin and explicit private output path before consuming
    # a one-time code. A placeholder is never a usable credential.
    try:
        client = Client(args.url, "", None)
    except BoardError:
        raise PairingError("Invalid trusted board URL.", exit_code=2) from None
    path = private_path(args.save_token)
    if path.exists():
        raise PairingError("Token file already exists; choose a fresh private file.", exit_code=4)
    # Verify DPAPI works in this exact user context before spending the code.
    if os.name == "nt":
        check = {"probe": "workboard-pairing-protection"}
        if dpapi(dpapi(b"probe", check), check, decrypt=True) != b"probe":
            raise PairingError("Windows token protection preflight failed.", exit_code=3)
    code = read_code(args.code_stdin)
    fd = None
    created = False
    identity = None
    saved = False
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        created = True
        st = os.fstat(fd)
        identity = (st.st_dev, st.st_ino)
        try:
            value, _ = client.request("POST", "/pairings/redeem", {"code": code},
                                      auth=False, idempotent=False)
        except BoardError as exc:
            if exc.status == 401:
                raise PairingError("Pairing code is invalid, expired or no longer available.", exit_code=5) from None
            # A lost response can mean a child was issued. Never retry
            # automatically, and never echo the remote error/code.
            raise PairingError("Pairing redemption not confirmed. Inspect member credentials; revoke an orphaned child before issuing another code.", exit_code=3) from None
        token, metadata = validate_receipt(value, args.url)
        document = encode_token(token, metadata)
        raw = canonical(document) + b"\n"
        with os.fdopen(fd, "wb") as file:
            fd = None
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
        saved = True
        mismatch = args.project is not None and args.project != metadata["project"]
        return {"saved": True, "protection": document["protection"],
                "credential_id": metadata["credential_id"], "member_id": metadata["member_id"],
                "project": metadata["project"], "machine_kind": metadata["machine_kind"],
                "machine_label": metadata["machine_label"], "registered": False,
                "expected_project_mismatch": mismatch}
    except OSError:
        raise PairingError("Could not save the private token file. If redemption was attempted, inspect and revoke any orphaned child credential.", exit_code=3) from None
    finally:
        if fd is not None:
            os.close(fd)
        if created and not saved:
            # Remove only our freshly created placeholder, never an existing path.
            # No bearer is printed or placed in a fallback file.
            try:
                st = path.lstat()
                if not path.is_symlink() and (st.st_dev, st.st_ino) == identity:
                    path.unlink(missing_ok=True)
            except OSError:
                pass
