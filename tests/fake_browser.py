"""A stand-in browser for tests: speaks the DevTools pipe protocol.

It finds the pipe where a real browser does: on descriptors 3 and 4, or, on Windows,
in the handles that ``--remote-debugging-io-pipes`` names.

Run as the "browser binary" by the tests of ``productivity_agent_tools.browser``. Its
behavior is chosen with the FAKE_BROWSER environment variable.
"""

import json
import os
import signal
import subprocess
import sys
import time

MODE = os.environ.get("FAKE_BROWSER", "normal")


def pipe() -> tuple[int, int]:
    if sys.platform == "win32":
        import msvcrt

        (named,) = [arg for arg in sys.argv if arg.startswith("--remote-debugging-io-pipes=")]
        read, write = (int(handle) for handle in named.split("=", 1)[1].split(","))
        return msvcrt.open_osfhandle(read, os.O_RDONLY), msvcrt.open_osfhandle(write, 0)
    return 3, 4


IN, OUT = pipe()


def send(message: dict[str, object]) -> None:
    raw = json.dumps(message).encode() + b"\0"
    # Split every message in two writes, so the reader has to reassemble it.
    os.write(OUT, raw[:7])
    os.write(OUT, raw[7:])


def answer(request: dict[str, object]) -> dict[str, object] | None:
    method = request["method"]
    if method == "Browser.getVersion":
        return {"product": "Fake/1.0"}
    if method == "Target.getTargets":
        if MODE == "vanish":
            sys.exit(0)
        opened = sys.argv[-1]
        if MODE == "hidden":
            # Chrome 159 when policy turns developer tools off: workers, but no pages.
            return {"targetInfos": [{"type": "service_worker", "url": opened + "worker.js"}]}
        return {
            "targetInfos": [
                {"type": "page", "url": opened + "home?tab=1"},
                {"type": "page", "url": opened.rstrip("/")},
                {"type": "page", "url": "https://sign-in.example/sso?SAMLRequest=x"},
                {"type": "service_worker", "url": opened + "worker.js"},
                "not an object",
            ]
        }
    if method == "Target.setDiscoverTargets":
        return None if MODE == "refuse" else {}
    if method == "Storage.getCookies":
        if MODE == "refuse":
            return None
        flags = [
            arg
            for arg in sys.argv
            if arg.startswith("--") and not arg.startswith("--remote-debugging-io-pipes=")
        ]
        return {
            "cookies": [
                {"name": "JSESSIONID", "value": "abc", "domain": "desk.example"},
                {"name": "route", "value": "r1", "domain": ".example"},
                {"name": "other", "value": "no", "domain": "elsewhere.test"},
                {"name": "", "value": "nameless", "domain": "desk.example"},
                {"name": "flags", "value": "|".join(sorted(flags)), "domain": "desk.example"},
            ]
        }
    return {}


def main() -> None:
    if MODE == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    buffer = b""
    while True:
        chunk = os.read(IN, 65536)
        if not chunk:
            return
        buffer += chunk
        while b"\0" in buffer:
            raw, buffer = buffer.split(b"\0", 1)
            request = json.loads(raw)
            if MODE in ("silent", "stubborn") and request["method"] != "Browser.getVersion":
                if MODE == "stubborn":
                    time.sleep(30)
                continue
            if request["method"] == "Browser.close" and MODE != "deaf":
                if MODE == "linger":
                    # Leave a process behind that still holds the reply pipe, as a
                    # browser that keeps running in the background does.
                    subprocess.Popen(
                        [sys.executable, "-c", "import time; time.sleep(3)"],
                        close_fds=False,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                send({"id": request["id"], "result": {}})
                return
            send({"method": "Target.targetCreated", "params": {}})
            if request["method"] == "Target.setDiscoverTargets" and MODE != "refuse":
                # A redirect a tab passed through, then a worker that is not a page.
                fleeting = {"type": "page", "url": "https://app.example/back#code=fleeting"}
                worker = {"type": "service_worker", "url": "https://app.example/sw.js"}
                send({"method": "Target.targetInfoChanged", "params": {"targetInfo": fleeting}})
                send({"method": "Target.targetCreated", "params": {"targetInfo": worker}})
            result = answer(request)
            if result is None:
                send({"id": request["id"], "error": {"code": -32000, "message": "Not allowed"}})
            else:
                send({"id": request["id"], "result": result})


if __name__ == "__main__":
    main()
