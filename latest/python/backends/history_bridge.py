"""Read/execute native history over a current-user pipe, without SendCommand macros."""
import json
import time


def exchange(pid, request, timeout=35.0):
    import win32con, win32file, win32pipe
    import win32api, win32security
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    try:
        sid = win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])
    finally:
        token.Close()
    name = "\\\\.\\pipe\\CadMcpHistory-" + sid + "-" + str(pid)
    connect_deadline = time.monotonic() + 1.0
    while True:
        try:
            handle = win32file.CreateFile(name, win32con.GENERIC_READ | win32con.GENERIC_WRITE,
                                         0, None, win32con.OPEN_EXISTING, 0, None)
            break
        except Exception as exc:
            # The listener reopens between requests. Retry only connection acquisition,
            # before writing any request bytes; the operation itself is never replayed.
            if getattr(exc, "winerror", exc.args[0] if exc.args else None) in (2, 231) and time.monotonic() < connect_deadline:
                time.sleep(.02)
                continue
            from cad_mcp_paths import native_dll
            raise RuntimeError("Native history bridge unavailable or busy. Load " + str(native_dll("CadMcpHistory2026")) + " in AutoCAD if needed. No history operation was sent.") from exc
    try:
        data = json.dumps(request, ensure_ascii=True, separators=(",", ":")).encode() + b"\n"
        win32file.WriteFile(handle, data)  # Exactly one dispatch; never replay on failure.
        deadline = time.monotonic() + timeout
        received = bytearray()
        while b"\n" not in received:
            _, available, _ = win32pipe.PeekNamedPipe(handle, 0)
            if available:
                _, chunk = win32file.ReadFile(handle, min(available, 65536))
                received.extend(chunk)
                if len(received) > 1024 * 1024:
                    raise RuntimeError("History reply exceeded its limit; inspect drawing state")
            else:
                if time.monotonic() > deadline:
                    raise RuntimeError("History reply timed out; operation may have completed. Inspect drawing state before retrying")
                time.sleep(.02)
        return json.loads(received.split(b"\n", 1)[0])
    finally:
        win32file.CloseHandle(handle)


def run(action):
    import os
    import win32api, win32security
    from . import com_backend as com
    if action not in {"undo", "redo"}:
        raise ValueError("Only undo/redo are supported")
    # Do not touch COM between undo and redo: even automation commands can
    # terminate the redo chain. The native pipe supplies and binds document identity.
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    try:
        sid = win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])
    finally:
        token.Close()
    prefix = "CadMcpHistory-" + sid + "-"
    pids = [int(name[len(prefix):]) for name in os.listdir("\\\\.\\pipe\\") if name.startswith(prefix) and name[len(prefix):].isdigit()]
    if not pids:
        from cad_mcp_paths import native_dll
        raise RuntimeError("Load native history module in AutoCAD: " + str(native_dll("CadMcpHistory2026")) + "; no operation was sent")
    cached = com._COM_STATE.get("cad_pid")
    pid = cached if cached in pids else pids[0] if len(pids) == 1 else None
    if pid is None:
        raise RuntimeError("Multiple AutoCAD instances; query system_status to establish the target before undo/redo")
    context = exchange(pid, {"action": "context"})
    if not context.get("ok") or "identity" not in context:
        raise RuntimeError("Native history module needs updating; restart AutoCAD after installation. No operation was sent")
    return exchange(pid, {"action": action, "document": context["document"], "identity": context["identity"]})
