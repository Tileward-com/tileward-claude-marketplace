#!/usr/bin/env python3
"""Where the guard hook may send a prompt: the organisation's allowlist, TLS and loopback.

Two kinds of check on the same rules. PROBES import the hook and read what it decided about
TILEWARD_API, which needs no network. RUNS execute the hook as Claude Code does, with a watch on
every name lookup and connection, and check where it actually went.

    python3 tests/gateway_allowlist.py      # one line per check, exits 1 on any failure

The rules under test:
    * With no TILEWARD_ALLOWED_HOSTS, only the hosted gateway is used.
    * With it set, TILEWARD_API must name a listed host. A host that is not listed is refused, and
      the hosted gateway is never used in its place.
    * Plain http is refused except to loopback, even for a listed host.
    * A refusal blocks the prompt (exit 2) whatever TILEWARD_FAIL_OPEN says.
    * A listed loopback gateway is used, and its decision is honoured.
"""
from __future__ import annotations

import http.server
import json
import pathlib
import re
import subprocess
import sys
import threading
from typing import Any

HOOKS = pathlib.Path(__file__).resolve().parent.parent / "plugins" / "tileward-guard" / "hooks"
GUARD = HOOKS / "tileward_guard_hook.py"

HOSTED = "https://api.tileward.com/v1/guard"
# A reserved name: it never resolves, and every case that uses it is refused before a connection.
GATEWAY = "gateway.corp.example"
KEY = "test_placeholder_not_a_real_key"
USER_AGENT = "tileward-guard-hook/1.0"
PROMPT = '{"prompt":"hi"}'
BLOCK, ALLOW = 2, 0

# Every run starts from an empty environment, so no TILEWARD_* setting in the shell can decide a
# case. no_proxy=* makes urllib read only environment proxy settings and then bypass them; on macOS
# it would otherwise fall back to the system proxy, and every connection would go somewhere else.
BASE_ENV = {"PATH": "/usr/bin:/bin", "PYTHONPATH": "", "no_proxy": "*"}

PROBE = """
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("guard_hook", sys.argv[1])
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)
print("PROBE " + json.dumps({"api": hook.API, "refusal": hook.API_REFUSAL}))
"""

# The hook runs under this wrapper. Every name lookup and connection is recorded, and any target not
# named in argv is refused with OSError, which the hook reports as an unreachable guard.
WATCH = """
import json, runpy, sys
lookups_ok = set(json.loads(sys.argv[1]))
connects_ok = {tuple(c) for c in json.loads(sys.argv[2])}
seen = {"lookups": [], "connects": []}
def audit(event, args):
    if event == "socket.getaddrinfo":
        seen["lookups"].append(args[0])
        if args[0] not in lookups_ok:
            raise OSError("test: lookup of %s refused" % (args[0],))
    elif event == "socket.connect" and isinstance(args[1], tuple) and len(args[1]) >= 2:
        target = (args[1][0], args[1][1])
        seen["connects"].append(list(target))
        if target not in connects_ok:
            raise OSError("test: connection to %s refused" % (target,))
sys.addaudithook(audit)
try:
    runpy.run_path(sys.argv[3], run_name="__main__")
finally:
    print("AUDIT " + json.dumps(seen), file=sys.stderr)
"""

# (name, environment, expected endpoint: None means the hook must refuse)
PROBES: list[tuple[str, dict[str, str], str | None]] = [
    ("unset: hosted gateway is used", {}, HOSTED),
    ("empty TILEWARD_API: hosted gateway is used", {"TILEWARD_API": ""}, HOSTED),
    ("hosted gateway named explicitly is used", {"TILEWARD_API": HOSTED}, HOSTED),
    ("empty allowlist is the default", {"TILEWARD_ALLOWED_HOSTS": "  "}, HOSTED),
    ("listed https gateway is used",
     {"TILEWARD_API": f"https://{GATEWAY}/v1/guard", "TILEWARD_ALLOWED_HOSTS": GATEWAY},
     f"https://{GATEWAY}/v1/guard"),
    ("host comparison ignores case",
     {"TILEWARD_API": f"https://{GATEWAY.upper()}/v1/guard", "TILEWARD_ALLOWED_HOSTS": GATEWAY},
     f"https://{GATEWAY.upper()}/v1/guard"),
    ("allowlist may name several hosts, with spaces",
     {"TILEWARD_API": f"https://{GATEWAY}/v1/guard",
      "TILEWARD_ALLOWED_HOSTS": f" other.corp.example , {GATEWAY} "},
     f"https://{GATEWAY}/v1/guard"),
    ("unlisted https host is refused when no allowlist is set",
     {"TILEWARD_API": f"https://{GATEWAY}/v1/guard"}, None),
    ("unlisted host is refused, not replaced by the hosted gateway",
     {"TILEWARD_API": "https://evil.example/v1/guard", "TILEWARD_ALLOWED_HOSTS": GATEWAY}, None),
    ("hosted gateway is refused once an organisation list is set",
     {"TILEWARD_ALLOWED_HOSTS": GATEWAY}, None),
    ("hosted gateway named but not listed is refused",
     {"TILEWARD_API": HOSTED, "TILEWARD_ALLOWED_HOSTS": GATEWAY}, None),
    ("a listed name in the userinfo does not make the host listed",
     {"TILEWARD_API": f"https://{GATEWAY}@evil.example/v1/guard",
      "TILEWARD_ALLOWED_HOSTS": GATEWAY}, None),
    ("credentials in the URL are refused",
     {"TILEWARD_API": f"https://user:secret@{GATEWAY}/v1/guard",
      "TILEWARD_ALLOWED_HOSTS": GATEWAY}, None),
    ("plain http to a listed name is refused",
     {"TILEWARD_API": f"http://{GATEWAY}/v1/guard", "TILEWARD_ALLOWED_HOSTS": GATEWAY}, None),
    ("plain http to a listed private address is refused",
     {"TILEWARD_API": "http://10.0.0.5:8080/v1/guard", "TILEWARD_ALLOWED_HOSTS": "10.0.0.5"}, None),
    ("plain http to listed 127.0.0.1 is used",
     {"TILEWARD_API": "http://127.0.0.1:8080/v1/guard", "TILEWARD_ALLOWED_HOSTS": "127.0.0.1"},
     "http://127.0.0.1:8080/v1/guard"),
    ("plain http to listed localhost is used",
     {"TILEWARD_API": "http://localhost:8080/v1/guard", "TILEWARD_ALLOWED_HOSTS": "localhost"},
     "http://localhost:8080/v1/guard"),
    ("plain http to listed IPv6 loopback is used",
     {"TILEWARD_API": "http://[::1]:8080/v1/guard", "TILEWARD_ALLOWED_HOSTS": "[::1]"},
     "http://[::1]:8080/v1/guard"),
    ("plain http to unlisted loopback is refused",
     {"TILEWARD_API": "http://127.0.0.1:8080/v1/guard", "TILEWARD_ALLOWED_HOSTS": GATEWAY}, None),
    ("other schemes are refused",
     {"TILEWARD_API": f"ftp://{GATEWAY}/v1/guard", "TILEWARD_ALLOWED_HOSTS": GATEWAY}, None),
    ("a URL with no scheme is refused",
     {"TILEWARD_API": f"{GATEWAY}/v1/guard", "TILEWARD_ALLOWED_HOSTS": GATEWAY}, None),
    ("an unparseable URL is refused", {"TILEWARD_API": "https://[", "TILEWARD_ALLOWED_HOSTS": GATEWAY}, None),
    ("an out-of-range port is refused",
     {"TILEWARD_API": f"https://{GATEWAY}:99999/v1/guard", "TILEWARD_ALLOWED_HOSTS": GATEWAY}, None),
    ("a list that is only commas refuses everything", {"TILEWARD_ALLOWED_HOSTS": ", ,"}, None),
    ("a list entry that is a URL is refused", {"TILEWARD_ALLOWED_HOSTS": f"https://{GATEWAY}"}, None),
    ("a wildcard list entry is refused", {"TILEWARD_ALLOWED_HOSTS": "*.corp.example"}, None),
]

FAILURES: list[str] = []
CHECKS = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if ok:
        print(f"ok    {name}")
    else:
        FAILURES.append(name)
        print(f"FAIL  {name}" + (f": {detail}" if detail else ""))


def decide(env: dict[str, str]) -> tuple[str, str]:
    """What the hook decides for this configuration: (endpoint, refusal). Nothing is requested."""
    result = subprocess.run(
        [sys.executable, "-c", PROBE, str(GUARD)],
        capture_output=True, text=True, env=BASE_ENV | env, cwd=HOOKS, timeout=60,
    )
    line = next((x for x in result.stdout.splitlines() if x.startswith("PROBE ")), None)
    if line is None:
        return "", f"probe did not report: {result.stderr.strip()[-200:]}"
    got = json.loads(line[len("PROBE "):])
    return got["api"], got["refusal"]


def run(
    env: dict[str, str],
    lookups_ok: tuple[str, ...] = (),
    connects_ok: tuple[tuple[str, int], ...] = (),
) -> tuple[int, str, dict[str, Any]]:
    """Run the hook with a prompt on stdin. Returns (exit code, stderr, what the watch recorded)."""
    result = subprocess.run(
        [sys.executable, "-c", WATCH, json.dumps(list(lookups_ok)),
         json.dumps([list(c) for c in connects_ok]), str(GUARD)],
        input=PROMPT, capture_output=True, text=True, env=BASE_ENV | env, cwd=HOOKS, timeout=60,
    )
    found = re.search(r"^AUDIT (\{.*\})$", result.stderr, re.MULTILINE)
    audit: dict[str, Any] = json.loads(found.group(1)) if found else {"lookups": [], "connects": [], "missing": True}
    stderr = re.sub(r"^AUDIT .*\n?", "", result.stderr, flags=re.MULTILINE)
    return result.returncode, stderr, audit


class Gateway:
    """A loopback gateway that answers every check with the verdict it is given, and keeps each request."""

    def __init__(self, allowed: bool) -> None:
        self.requests: list[dict[str, str]] = []
        seen = self.requests

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(min(size, 65536)).decode(errors="replace")
                seen.append({
                    "path": self.path,
                    "authorization": self.headers.get("Authorization") or "",
                    "user_agent": self.headers.get("User-Agent") or "",
                    "body": body,
                })
                reply = json.dumps({"cost_micros": 0, "result": {"allowed": allowed}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, format: str, *args: Any) -> None:
                return  # keep the test output to one line per check

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port: int = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def check_probes() -> None:
    for name, env, want in PROBES:
        endpoint, refusal = decide(env)
        if want is None:
            check(name, refusal != "" and endpoint == "", f"endpoint {endpoint!r}, refusal {refusal!r}")
        else:
            check(name, refusal == "" and endpoint == want, f"endpoint {endpoint!r}, refusal {refusal!r}")


def check_runs() -> None:
    # 1. A listed loopback gateway is used: the request reaches it, with the key and the agent name.
    gw = Gateway(allowed=True)
    try:
        url = f"http://127.0.0.1:{gw.port}/v1/guard"
        code, stderr, audit = run(
            {"TILEWARD_API_KEY": KEY, "TILEWARD_API": url, "TILEWARD_ALLOWED_HOSTS": "127.0.0.1",
             "TILEWARD_ACTOR": "-"},
            lookups_ok=("127.0.0.1",), connects_ok=(("127.0.0.1", gw.port),),
        )
        got = gw.requests[0] if gw.requests else {}
        check("listed loopback gateway: the prompt is allowed by its decision", code == ALLOW,
              f"exit {code}: {stderr.strip()[:200]}")
        check("listed loopback gateway: it received exactly one request",
              len(gw.requests) == 1 and got.get("path") == "/v1/guard", str(gw.requests)[:200])
        check("listed loopback gateway: the request carries the key",
              got.get("authorization") == f"Bearer {KEY}")
        check("listed loopback gateway: the request names the agent",
              got.get("user_agent") == USER_AGENT, got.get("user_agent", ""))
        check("listed loopback gateway: nothing else was contacted",
              audit["connects"] == [["127.0.0.1", gw.port]] and audit["lookups"] == ["127.0.0.1"], str(audit))
    finally:
        gw.close()

    # 2. The same gateway's refusal is honoured: the prompt is blocked.
    gw = Gateway(allowed=False)
    try:
        url = f"http://127.0.0.1:{gw.port}/v1/guard"
        code, stderr, _audit = run(
            {"TILEWARD_API_KEY": KEY, "TILEWARD_API": url, "TILEWARD_ALLOWED_HOSTS": "127.0.0.1",
             "TILEWARD_ACTOR": "-"},
            lookups_ok=("127.0.0.1",), connects_ok=(("127.0.0.1", gw.port),),
        )
        check("listed loopback gateway: its refusal blocks the prompt",
              code == BLOCK and "off-policy" in stderr, f"exit {code}: {stderr.strip()[:200]}")
    finally:
        gw.close()

    # 3. A refused host is never contacted, and the hosted gateway is not used instead, even when
    #    TILEWARD_FAIL_OPEN asks for allow.
    refused_cases = [
        ("no allowlist", {"TILEWARD_API": f"https://{GATEWAY}/v1/guard"}),
        ("an allowlist that does not list it",
         {"TILEWARD_API": f"https://{GATEWAY}/v1/guard", "TILEWARD_ALLOWED_HOSTS": "other.corp.example"}),
        ("plain http to a listed name",
         {"TILEWARD_API": f"http://{GATEWAY}/v1/guard", "TILEWARD_ALLOWED_HOSTS": GATEWAY}),
    ]
    for label, env in refused_cases:
        code, stderr, audit = run({"TILEWARD_API_KEY": KEY, "TILEWARD_FAIL_OPEN": "1"} | env)
        check(f"refused ({label}): blocked even with TILEWARD_FAIL_OPEN",
              code == BLOCK and "[Tileward]" in stderr, f"exit {code}: {stderr.strip()[:200]}")
        check(f"refused ({label}): no name looked up and no connection made",
              audit["lookups"] == [] and audit["connects"] == [], str(audit))

    # 4. A hosted gateway that the organisation did not list is refused.
    code, stderr, audit = run({"TILEWARD_API_KEY": KEY, "TILEWARD_ALLOWED_HOSTS": GATEWAY})
    check("organisation list without the hosted gateway: the hosted gateway is not contacted",
          audit["lookups"] == [] and audit["connects"] == [] and code == BLOCK, str(audit))

    # 5. With nothing set, the hosted gateway is still the one contacted. The watch refuses the
    #    lookup, so the failed contact blocks the prompt.
    code, stderr, audit = run({"TILEWARD_API_KEY": KEY})
    check("default: the hosted gateway is the name looked up",
          audit["lookups"] == ["api.tileward.com"], str(audit))
    check("default: an unreachable hosted gateway blocks the prompt",
          code == BLOCK and "unreachable" in stderr, f"exit {code}: {stderr.strip()[:200]}")

    # 6. A listed https gateway is the one contacted, and only it.
    code, stderr, audit = run(
        {"TILEWARD_API_KEY": KEY, "TILEWARD_API": f"https://{GATEWAY}/v1/guard",
         "TILEWARD_ALLOWED_HOSTS": GATEWAY},
    )
    check("listed https gateway: that name is the one looked up",
          audit["lookups"] == [GATEWAY], str(audit))
    check("listed https gateway: an unreachable gateway blocks the prompt",
          code == BLOCK and "unreachable" in stderr, f"exit {code}: {stderr.strip()[:200]}")


def main() -> int:
    check_probes()
    check_runs()
    print(f"\n{CHECKS - len(FAILURES)}/{CHECKS} passed")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
