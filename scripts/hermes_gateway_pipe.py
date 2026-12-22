"""Local-only Hermes Gateway control pipe/socket client (zero secrets, OS-ACL authenticated).

Speaks the Hermes 1.0.7 control protocol (`identify`, `status`, `session-ticket`) over:
- Windows: `\\\\.\\pipe\\hermes-gateway-<sha256(normcase(resolved_home))[:16]>` with
  overlapped I/O and strict same-user SID + elevation verification.
- POSIX: `$HERMES_HOME/gateway.sock` (or validated `gateway.sock.path` pointer).

Never reads `.env`, `auth.json`, `credentials/`, `vault/`, or `webapp/session-token`.
Single-use tickets are wrapped in `TicketGrant` with `repr=False` so they never leak.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import pathlib
import socket
import sys
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

CONTROL_PROTOCOL_VERSION = 1
_MAX_RESPONSE_BYTES = 512 * 1024
_PIPE_CLIENT_SQOS = 0x00100000 | 0x00010000  # SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class GatewayControlError(RuntimeError):
    """Structured refusal or connectivity error from the local Hermes gateway control channel."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class TicketGrant:
    """Single-use loopback WebSocket bootstrap grant; `ticket` is omitted from repr()."""

    api_origin: str
    ws_url: str
    instance_id: str
    profile_id: str
    profile_name: str
    control_home: str
    pid: int | None
    expires_in_seconds: int
    ticket: str = field(repr=False)


def home_hash(home: pathlib.Path) -> str:
    canonical = os.path.normcase(str(pathlib.Path(home).expanduser().resolve(strict=False)))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def windows_pipe_name(home: pathlib.Path) -> str:
    return rf"\\.\pipe\hermes-gateway-{home_hash(home)}"


def _resolve_posix_socket(home: pathlib.Path) -> pathlib.Path | None:
    direct = home / "gateway.sock"
    if direct.exists():
        return direct
    pointer = home / "gateway.sock.path"
    if pointer.is_file():
        target = pointer.read_text(encoding="utf-8-sig").strip()
        if target and pathlib.Path(target).exists():
            return pathlib.Path(target)
    return None


def _is_loopback_origin(origin: str) -> bool:
    if not isinstance(origin, str) or not origin:
        return False
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in _LOOPBACK_HOSTS and bool(parsed.port)


def assert_not_teammate_worker() -> None:
    """Defense-in-depth guard: refuse dispatch/reply/cancel if invoked inside an AGY teammate worker."""
    for var in ("TEMP", "TMP", "TMPDIR"):
        val = os.environ.get(var, "").replace("\\", "/").lower()
        if "/hermes-teammates/work/" in val:
            raise GatewayControlError(
                "recursive_worker_blocked",
                "Refusing Hermes gateway control call from inside an AGY teammate worker environment.",
            )


# ── Windows SID-verified overlapped Named Pipe transport ─────────────────────

if sys.platform == "win32":
    from ctypes import wintypes
    import _winapi

    def _api(dll: Any, name: str, result: Any, args: list[Any]) -> Any:
        fn = getattr(dll, name)
        fn.restype = result
        fn.argtypes = args
        return fn

    def _sid_text(sid_ptr: Any) -> str:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        a = ctypes.WinDLL("advapi32", use_last_error=True)
        text = wintypes.LPWSTR()
        convert = _api(a, "ConvertSidToStringSidW", wintypes.BOOL, [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)])
        if not convert(sid_ptr, ctypes.byref(text)):
            raise PermissionError("cannot encode Windows SID")
        try:
            return text.value or ""
        finally:
            _api(k, "LocalFree", ctypes.c_void_p, [ctypes.c_void_p])(ctypes.cast(text, ctypes.c_void_p))

    def _process_sid_and_elevated(pid: int) -> tuple[str, bool]:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        a = ctypes.WinDLL("advapi32", use_last_error=True)
        open_proc = _api(k, "OpenProcess", wintypes.HANDLE, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD])
        close_handle = _api(k, "CloseHandle", wintypes.BOOL, [wintypes.HANDLE])
        open_token = _api(
            a, "OpenProcessToken", wintypes.BOOL,
            [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)],
        )
        token_info = _api(
            a, "GetTokenInformation", wintypes.BOOL,
            [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)],
        )
        proc = open_proc(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not proc:
            raise PermissionError(f"cannot open peer process PID {pid} for SID verification")
        token = wintypes.HANDLE()
        try:
            if not open_token(proc, 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
                raise PermissionError(f"cannot query token for PID {pid}")
            length = wintypes.DWORD()
            token_info(token, 1, None, 0, ctypes.byref(length))  # TokenUser = 1
            buf = ctypes.create_string_buffer(length.value)
            if not token_info(token, 1, buf, length, ctypes.byref(length)):
                raise PermissionError("cannot read TokenUser")
            sid = _sid_text(ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0])
            elev = wintypes.DWORD()
            elev_len = wintypes.DWORD(ctypes.sizeof(elev))
            elevated = False
            if token_info(token, 20, ctypes.byref(elev), elev_len, ctypes.byref(elev_len)):  # TokenElevation = 20
                elevated = bool(elev.value)
            return sid, elevated
        finally:
            if token:
                close_handle(token)
            close_handle(proc)

    def _verify_pipe_server(handle: int) -> int:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        get_pid = _api(k, "GetNamedPipeServerProcessId", wintypes.BOOL, [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)])
        server_pid = wintypes.ULONG()
        if not get_pid(handle, ctypes.byref(server_pid)):
            raise PermissionError("cannot determine named pipe server PID")
        own_sid, own_elevated = _process_sid_and_elevated(os.getpid())
        srv_sid, srv_elevated = _process_sid_and_elevated(int(server_pid.value))
        if srv_sid != own_sid:
            raise PermissionError("named pipe server belongs to a different user")
        if srv_elevated and not own_elevated:
            raise PermissionError(
                f"gateway (PID {server_pid.value}) is elevated while this client is not; refusing pipe attach"
            )
        return int(server_pid.value)

    def _remaining_ms(deadline: float) -> int:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("gateway control pipe timed out")
        return max(1, int(remaining * 1000))

    def _complete_overlapped(ov: Any, deadline: float) -> int:
        try:
            wait_res = _winapi.WaitForSingleObject(ov.event, _remaining_ms(deadline))
            if wait_res != _winapi.WAIT_OBJECT_0:
                raise TimeoutError("gateway control pipe timed out")
            transferred, err = ov.GetOverlappedResult(False)
            if err:
                raise OSError(err, "gateway control pipe I/O failed")
            return int(transferred)
        except BaseException:
            ov.cancel()
            ov.GetOverlappedResult(True)
            raise

    def _exchange_windows_pipe(home: pathlib.Path, request_bytes: bytes, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        pipe_name = windows_pipe_name(home)
        _remaining_ms(deadline)
        while True:
            try:
                handle = _winapi.CreateFile(
                    pipe_name,
                    0xC0000000,  # GENERIC_READ | GENERIC_WRITE
                    0,
                    _winapi.NULL,
                    _winapi.OPEN_EXISTING,
                    _winapi.FILE_FLAG_OVERLAPPED | _PIPE_CLIENT_SQOS,
                    _winapi.NULL,
                )
                break
            except OSError as exc:
                if exc.winerror == 2:
                    raise FileNotFoundError(f"Hermes gateway control pipe not found for {home}") from None
                if exc.winerror == 5:
                    raise PermissionError(f"Hermes gateway control pipe access denied for {home}") from None
                if exc.winerror != 231:  # ERROR_PIPE_BUSY
                    raise
                try:
                    _winapi.WaitNamedPipe(pipe_name, _remaining_ms(deadline))
                except OSError as wait_exc:
                    if wait_exc.winerror == 121:
                        raise TimeoutError("gateway control pipe busy timeout") from None
                    raise
        try:
            _verify_pipe_server(handle)
            payload = request_bytes.rstrip(b"\n") + b"\n"
            while payload:
                ov, _ = _winapi.WriteFile(handle, payload, overlapped=True)
                sent = _complete_overlapped(ov, deadline)
                if not sent:
                    raise ConnectionError("gateway control pipe closed during write")
                payload = payload[sent:]
            chunks = bytearray()
            while b"\n" not in chunks:
                ov, _ = _winapi.ReadFile(handle, min(4096, _MAX_RESPONSE_BYTES + 1 - len(chunks)), overlapped=True)
                count = _complete_overlapped(ov, deadline)
                if not count:
                    raise ConnectionError("gateway control pipe closed before response")
                chunks.extend(ov.getbuffer()[:count])
                if len(chunks) > _MAX_RESPONSE_BYTES:
                    raise PermissionError("gateway control response exceeded size cap")
            return bytes(chunks).split(b"\n", 1)[0]
        finally:
            _winapi.CloseHandle(handle)


def _exchange_posix_socket(home: pathlib.Path, request_bytes: bytes, timeout: float) -> bytes:
    sock_path = _resolve_posix_socket(home)
    if sock_path is None:
        raise FileNotFoundError(f"Hermes gateway control socket not found for {home}")
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(sock_path))
        sock.sendall(request_bytes.rstrip(b"\n") + b"\n")
        chunks = bytearray()
        while b"\n" not in chunks:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("gateway control socket timed out")
            sock.settimeout(rem)
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("gateway control socket closed before response")
            chunks.extend(chunk)
            if len(chunks) > _MAX_RESPONSE_BYTES:
                raise PermissionError("gateway control response exceeded size cap")
        return bytes(chunks).split(b"\n", 1)[0]


def raw_control_exchange(home: pathlib.Path, request_bytes: bytes, timeout: float = 3.0) -> bytes:
    """Send one JSON request line to the gateway control pipe/socket and return the reply line."""
    resolved = pathlib.Path(home).expanduser().resolve(strict=False)
    if sys.platform == "win32":
        return _exchange_windows_pipe(resolved, request_bytes, timeout)
    return _exchange_posix_socket(resolved, request_bytes, timeout)


def query_control(
    home: pathlib.Path,
    verb: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = 3.0,
    exchange_fn: Any = None,
) -> dict[str, Any]:
    """Invoke a v1 control verb (`identify`, `status`, `session-ticket`) and return `result`."""
    req: dict[str, Any] = {"protocol": CONTROL_PROTOCOL_VERSION, "id": 1, "verb": verb}
    if params is not None:
        req["params"] = params
    encoded = json.dumps(req, separators=(",", ":")).encode("utf-8") + b"\n"
    ex = exchange_fn or raw_control_exchange
    try:
        raw_reply = ex(pathlib.Path(home), encoded, timeout)
    except FileNotFoundError as exc:
        raise GatewayControlError("gateway_offline", str(exc)) from exc
    except PermissionError as exc:
        raise GatewayControlError("gateway_permission_denied", str(exc)) from exc
    except TimeoutError as exc:
        raise GatewayControlError("gateway_timeout", str(exc)) from exc
    except OSError as exc:
        raise GatewayControlError("gateway_io_error", f"{type(exc).__name__}: {exc}") from exc

    line = raw_reply.split(b"\n", 1)[0]
    try:
        parsed = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise GatewayControlError("gateway_bad_reply", "Malformed JSON from gateway control socket") from exc
    if not isinstance(parsed, dict):
        raise GatewayControlError("gateway_bad_reply", "Non-object reply from gateway control socket")
    if parsed.get("ok") is not True:
        err_msg = str(parsed.get("error") or "Gateway control verb refused")
        raise GatewayControlError("gateway_refused", err_msg)
    result = parsed.get("result")
    if not isinstance(result, dict):
        raise GatewayControlError("gateway_bad_reply", "Missing result object in gateway control reply")
    return result


def resolve_profile_paths(hermes_home: pathlib.Path, profile: str = "default") -> tuple[pathlib.Path, str]:
    """Return `(profile_dir, canonical_profile_name)` matching Hermes profile layout."""
    name = (profile or "default").strip().lower()
    if not name or name == "default":
        return pathlib.Path(hermes_home).expanduser().resolve(strict=False), "default"
    return (pathlib.Path(hermes_home).expanduser() / "profiles" / name).resolve(strict=False), name


def discover_gateway(
    hermes_home: pathlib.Path,
    profile: str = "default",
    *,
    timeout: float = 3.0,
    exchange_fn: Any = None,
) -> dict[str, Any]:
    """Discover the running gateway serving `profile` (direct or multiplexed on default home)."""
    root_home = pathlib.Path(hermes_home).expanduser().resolve(strict=False)
    profile_home, profile_name = resolve_profile_paths(root_home, profile)

    candidates: list[pathlib.Path] = [profile_home]
    if profile_home != root_home:
        candidates.append(root_home)

    last_err: GatewayControlError | None = None
    for control_home in candidates:
        try:
            ident = query_control(control_home, "identify", timeout=timeout, exchange_fn=exchange_fn)
            status = None
            try:
                status = query_control(control_home, "status", timeout=timeout, exchange_fn=exchange_fn)
            except GatewayControlError:
                status = {}
            return {
                "online": True,
                "control_home": str(control_home),
                "profile_name": profile_name,
                "profile_home": str(profile_home),
                "identify": ident,
                "status": status or {},
            }
        except GatewayControlError as exc:
            last_err = exc
            if exc.code != "gateway_offline":
                raise
    raise last_err or GatewayControlError("gateway_offline", f"No running Hermes gateway for profile '{profile_name}'")


def _match_served_profile_id(
    identify: dict[str, Any],
    status: dict[str, Any],
    profile_home: pathlib.Path,
    profile_name: str,
) -> str:
    """Resolve the exact `profile_id` the gateway serves for `profile_home` (fail closed)."""
    target_norm = os.path.normcase(str(profile_home.resolve(strict=False)))
    served_entries = identify.get("served_profiles") or status.get("served_profiles")
    if isinstance(served_entries, list) and served_entries:
        for entry in served_entries:
            if isinstance(entry, dict):
                pid_val = entry.get("profile_id") or entry.get("home") or entry.get("hermes_home")
                pname = str(entry.get("profile") or entry.get("name") or "").strip().lower()
                if isinstance(pid_val, str) and os.path.normcase(str(pathlib.Path(pid_val).resolve(strict=False))) == target_norm:
                    return pid_val
                if pname and pname == profile_name and isinstance(pid_val, str) and pid_val:
                    return pid_val
            elif isinstance(entry, str) and entry.strip():
                if os.path.normcase(str(pathlib.Path(entry).resolve(strict=False))) == target_norm:
                    return entry
        raise GatewayControlError(
            "profile_not_served",
            f"Running gateway does not serve profile '{profile_name}' ({profile_home}).",
        )
    # Single-profile gateway: must match identify's own hermes_home or profile_id.
    own_home = identify.get("profile_id") or identify.get("hermes_home")
    if isinstance(own_home, str) and os.path.normcase(str(pathlib.Path(own_home).resolve(strict=False))) == target_norm:
        return own_home
    raise GatewayControlError(
        "profile_not_served",
        f"Running gateway serves '{own_home}', not requested profile '{profile_name}' ({profile_home}).",
    )


def _extract_api_origin(identify: dict[str, Any], status: dict[str, Any]) -> str:
    """Extract the loopback HTTP origin (e.g. `http://127.0.0.1:9120`) from gateway metadata."""
    for source in (identify, status):
        for key in ("api_origin", "session_api_origin", "loopback_origin", "webapp_origin"):
            val = source.get(key)
            if isinstance(val, str) and _is_loopback_origin(val):
                return val.rstrip("/")
        rt = source.get("session_runtime")
        if isinstance(rt, dict):
            for key in ("api_origin", "origin"):
                val = rt.get(key)
                if isinstance(val, str) and _is_loopback_origin(val):
                    return val.rstrip("/")
    raise GatewayControlError(
        "api_origin_unavailable",
        "Gateway identify/status did not advertise a loopback session API origin.",
    )


def mint_session_ticket(
    hermes_home: pathlib.Path,
    profile: str = "default",
    *,
    purpose: str = "interactive",
    scope: str | None = None,
    timeout: float = 5.0,
    exchange_fn: Any = None,
) -> TicketGrant:
    """Discover the live gateway serving `profile` and mint a single-use loopback WS ticket."""
    info = discover_gateway(hermes_home, profile, timeout=timeout, exchange_fn=exchange_fn)
    ident = info["identify"]
    status = info["status"]
    control_home = pathlib.Path(info["control_home"])
    profile_home = pathlib.Path(info["profile_home"])
    profile_name = info["profile_name"]

    state = ident.get("state") or status.get("state") or (
        (ident.get("session_runtime") or {}).get("state")
        if isinstance(ident.get("session_runtime"), dict) else None
    )
    if state and state not in ("ready", "running"):
        raise GatewayControlError("gateway_not_ready", f"Gateway state is '{state}', not ready.")

    instance_id = (
        ident.get("instance_id")
        or status.get("instance_id")
        or ((ident.get("session_runtime") or {}).get("instance_id") if isinstance(ident.get("session_runtime"), dict) else None)
    )
    if not isinstance(instance_id, str) or not instance_id:
        raise GatewayControlError("gateway_bad_reply", "Gateway identify/status missing instance_id.")

    profile_id = _match_served_profile_id(ident, status, profile_home, profile_name)
    api_origin = _extract_api_origin(ident, status)

    params: dict[str, Any] = {
        "profile_id": profile_id,
        "instance_id": instance_id,
        "purpose": purpose,
    }
    if scope:
        params["scope"] = scope

    grant = query_control(
        control_home,
        "session-ticket",
        params=params,
        timeout=timeout,
        exchange_fn=exchange_fn,
    )
    ticket = grant.get("ticket")
    if not isinstance(ticket, str) or not ticket:
        raise GatewayControlError("ticket_unavailable", "Gateway did not return a valid session ticket.")
    if grant.get("instance_id") and grant.get("instance_id") != instance_id:
        raise GatewayControlError("gateway_identity_changed", "Gateway instance_id changed during ticket mint.")

    ws_url = api_origin.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/api/ws"
    return TicketGrant(
        api_origin=api_origin,
        ws_url=ws_url,
        instance_id=instance_id,
        profile_id=profile_id,
        profile_name=profile_name,
        control_home=str(control_home),
        pid=ident.get("pid") if isinstance(ident.get("pid"), int) else None,
        expires_in_seconds=int(grant.get("expires_in_seconds") or 30),
        ticket=ticket,
    )
