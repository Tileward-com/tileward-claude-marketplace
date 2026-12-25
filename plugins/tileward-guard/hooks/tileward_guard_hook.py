#!/usr/bin/env python3
"""Tileward guard as a Claude Code UserPromptSubmit hook.

Claude Code runs this BEFORE the model sees a prompt: it pipes the event to stdin as JSON and
reads the exit code. Exit 2 blocks the prompt. That is what makes this a gate rather than advice.
The model is never asked to police itself, the policy is never sent to a model, and an off-policy
prompt costs zero generation tokens because nothing is generated.

This is deliberately NOT an MCP server. An MCP server exposes tools the model may choose to call
and the user may remove; it cannot intercept a prompt. A hook can, and with `allowManagedHooksOnly`
in managed settings an admin can install this so the user cannot remove it. See README.md.

FAIL-CLOSED by default: if the guard cannot be reached, or the payload cannot be read, the prompt
is BLOCKED. A control that allows everything whenever its backend is unreachable is not a control.
Set TILEWARD_FAIL_OPEN=1 to invert that if availability matters more to you than the policy.

BUT BE HONEST ABOUT THE LIMIT OF THAT PROMISE. Claude Code itself fails OPEN when a hook times out
or its command is missing: the prompt is sent, the error is only logged, and there is no
fail-closed flag in the hook spec to change that. So "fail closed" here means: for every failure
this script can still catch, it exits 2. It cannot catch its own absence.

    What this covers:      guard down, DNS/TLS failure, 401/403/revoked key, 402 no balance,
                           slow guard (see the timeout rule below), junk response, unset key,
                           unreadable payload, unhandled crash.
    What it CANNOT cover:  the script being deleted, made non-executable, or hanging past Claude
                           Code's own hook timeout. Those fail open, outside this process.
    Therefore:             TILEWARD_TIMEOUT must stay comfortably BELOW the hook's `timeout` in
                           settings.json (default 30s for UserPromptSubmit). At 5s vs 30s this
                           script always answers first, so the timeout that matters is ours and we
                           block on it. If you raise TILEWARD_TIMEOUT above the hook timeout, Claude
                           Code kills the script and allows the prompt: the gate quietly inverts.
                           Deploy via managed settings and monitor that the file exists.

EXIT CODES ARE THE WHOLE CONTRACT, AND THEY ARE A TRAP:
    2  -> blocked. The prompt does not reach the model, and stderr is shown to the USER (not fed
          to the model). This is the documented path for gates that must block deterministically.
    0  -> allowed.
    1  -> NOT a block. Claude Code treats any non-2 non-zero code as a non-blocking error, logs it,
          and runs the prompt anyway. So a hook that crashes, or that exits 1 on error, silently
          stops gating while still looking installed. Every path below exits 0 or 2, never 1, and
          the bare `except` at the bottom exists for exactly that reason.

WHY THIS SCRIPT RATHER THAN A `type: "http"` HOOK? Claude Code supports `type: "http"`, which
needs no local script, and /v1/guard/hook speaks the hook's contract: a 2xx whose body says
{"decision": "block"} is the only thing Claude Code blocks on, and that endpoint answers exactly
that, failing closed on a bad key, an empty balance or a missing prompt. (The plain /v1/guard, the
API address this script calls, answers a hook payload in that contract too.) The reason to run
this script instead is that an HTTP hook cannot block when Claude Code cannot reach us at all,
and a local process can.

This script ships as the `tileward-guard` plugin's UserPromptSubmit hook, which is how it should be
installed: the plugin handles delivery and updates, and an admin can force-enable it through managed
settings so the governed user cannot remove it. It still runs standalone. See README.md.

Config (environment):
    TILEWARD_API_KEY    required. The key whose BOUND POLICY decides. A key with no policy blocks
                        nothing, so bind one in the console first (Settings -> API keys).
    TILEWARD_API        default https://api.tileward.com/v1/guard. Must be https, except to a
                        loopback address. Its host must be listed in TILEWARD_ALLOWED_HOSTS.
    TILEWARD_ALLOWED_HOSTS  host names an organisation allows, comma-separated, no scheme or port.
                        Unset means api.tileward.com only. Once set it replaces that default.
                        A TILEWARD_API naming any other host is refused, never replaced.
    TILEWARD_TIMEOUT    seconds, default 5. Keep it well under the hook's own timeout.
    TILEWARD_FAIL_OPEN  1 = allow when the guard is unreachable. Default 0 = block. It never
                        turns a refused TILEWARD_API into an allow.
    TILEWARD_ACTOR      who this machine's prompts are attributed to in the audit report. Defaults
                        to the OS username; `-` sends nothing. It is a CLAIM, not proof: see below.
"""
from __future__ import annotations

import getpass
import ipaddress
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------------------
# TLS: explicit, auditable context.  The default urllib context does verify
# certificates, but PYTHONHTTPSVERIFY=0 in the environment can bypass that
# without our knowledge.  We create our own so the verification path is
# impossible to subvert from outside this file.
# ---------------------------------------------------------------------------
_DEFAULT_CTX = ssl.create_default_context()

# ---------------------------------------------------------------------------
# Where the guard may be asked. Only the hosted gateway is allowed by default. An organisation that
# runs its own gateway names the host in TILEWARD_ALLOWED_HOSTS (comma-separated host names, no
# scheme, no port) and points TILEWARD_API at it. The list replaces the default, so once it is set
# the hosted gateway is refused too unless it is listed. Set both in managed settings: a value a
# user can change is a value that can point the guard at a host that always answers "allowed".
#
# A TILEWARD_API naming a host outside the list is REFUSED. The prompt is blocked, and it is never
# quietly sent to the hosted gateway instead. Plain http is refused too, except to loopback.
#
# This runs at import time, outside the try/except around main(), and must not raise: an exception
# here exits 1, which Claude Code reads as a non-blocking error. So it returns a refusal, and main()
# turns that into a block.
# ---------------------------------------------------------------------------
HOSTED_API = "https://api.tileward.com/v1/guard"
HOSTED_HOST = "api.tileward.com"
_HOST_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _parse_allowed(raw: str) -> frozenset[str]:
    """Host names from TILEWARD_ALLOWED_HOSTS. Raises ValueError naming the first entry that is not one."""
    hosts: set[str] = set()
    for item in raw.split(","):
        entry = item.strip().lower()
        if not entry:
            continue
        literal = entry[1:-1] if entry.startswith("[") and entry.endswith("]") else entry
        if ":" in literal:
            try:
                ipaddress.ip_address(literal)
            except ValueError:
                raise ValueError(f"lists {item.strip()!r}, which is not a host name") from None
            hosts.add(literal)
        elif _HOST_NAME.fullmatch(literal):
            hosts.add(literal)
        else:
            raise ValueError(f"lists {item.strip()!r}, which is not a host name")
    return frozenset(hosts)


def _settle_endpoint(api: str, allowed_raw: str) -> tuple[str, str]:
    """Return (url, refusal). The prompt goes to url only when refusal is empty.

    Never raises. A refusal is a policy answer, not an outage, so main() blocks on it whatever
    TILEWARD_FAIL_OPEN says: an unreachable guard may be allowed, a guard we were told not to use
    may not.
    """
    try:
        allowed = _parse_allowed(allowed_raw) if allowed_raw else frozenset({HOSTED_HOST})
    except ValueError as e:
        return "", f"TILEWARD_ALLOWED_HOSTS {e}. Refusing every prompt until it is fixed."
    if not allowed:
        return "", "TILEWARD_ALLOWED_HOSTS lists no host names. Refusing every prompt until it is fixed."
    url = api or HOSTED_API
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        _port = parts.port  # ValueError when the port is not a number or is out of range
    except ValueError:
        return "", "TILEWARD_API is not a valid URL. Refusing every prompt until it is fixed."
    if "@" in parts.netloc:
        return "", "TILEWARD_API carries credentials in its URL. Refusing every prompt until it is fixed."
    if parts.scheme == "http":
        if not _is_loopback(host):
            return "", (f"TILEWARD_API uses plain http to {host or 'no host'}. Use https, or a loopback "
                        "address (localhost, 127.0.0.0/8 or ::1) for a gateway on this machine.")
    elif parts.scheme != "https":
        return "", "TILEWARD_API must be an https URL. Refusing every prompt until it is fixed."
    if host not in allowed:
        return "", (f"TILEWARD_API names {host or 'no host'}, which is not in TILEWARD_ALLOWED_HOSTS. "
                    "Nothing was sent.")
    return url, ""


API, API_REFUSAL = _settle_endpoint(
    os.environ.get("TILEWARD_API", "").strip(),
    os.environ.get("TILEWARD_ALLOWED_HOSTS", "").strip(),
)
KEY = os.environ.get("TILEWARD_API_KEY", "").strip()
DEFAULT_TIMEOUT = 5.0
# Ceiling on TILEWARD_TIMEOUT. hooks.json grants this script 15s; a value at or above that lets
# the harness kill it mid-request, and a killed command hook is a non-blocking error -- the gate
# would stop gating at exactly the moment the network was slowest. 14 keeps the last word here.
MAX_TIMEOUT = 14.0


def _timeout() -> float:
    """Seconds to wait for the guard before giving up. Parsed defensively, at import time.

    A bad value must not raise. Module-level code runs OUTSIDE the try/except around main(), so an
    exception escapes as a traceback and exit 1 -- the one non-zero code Claude Code reads as a
    non-blocking error, which means the prompt runs. This line used to be a bare float() and did
    exactly that: TILEWARD_TIMEOUT set to an empty string, to `5s`, or to any other unparseable
    text disabled the gate while leaving it installed and apparently healthy.

    Empty is the realistic way in, and it does not look like a mistake at the call site: `export
    TILEWARD_TIMEOUT=` in a shell profile, an empty value in a managed-settings env block, or a CI
    variable declared and never given a value. os.environ.get's default does not cover it, because
    the variable IS set -- it is set to nothing -- so the `or` below is doing the real work.

    Out-of-range values fall back to the default rather than clamping to the nearest edge. Someone
    who wrote a negative or an infinite timeout did not mean "as long as it takes"; they wrote
    something unusable, and the default is the only reading that is safe in both directions. The
    comparison also disposes of nan, which fails every ordering it is given.
    """
    try:
        value = float(os.environ.get("TILEWARD_TIMEOUT", "") or DEFAULT_TIMEOUT)
    except ValueError:
        return DEFAULT_TIMEOUT
    return value if 0 < value <= MAX_TIMEOUT else DEFAULT_TIMEOUT


TIMEOUT = _timeout()
FAIL_OPEN = os.environ.get("TILEWARD_FAIL_OPEN", "0") == "1"


def _actor() -> str:
    """WHO this check is attributed to, sent as X-Tileward-Actor and stored in the audit row.

    THIS IS A CLAIM, NOT AN ATTESTATION, and the distinction decides what you may do with it. This
    process runs on the governed person's own machine, under their own environment, so anyone who
    can set TILEWARD_ACTOR can type a colleague's name into it. Read it as an attribution aid for
    whoever reads the report, never as evidence in a disciplinary process. If you need identity that
    holds up, issue one API key per person: only an admin can mint keys, and the audit records
    key_id on every row without any of this.

    Defaults to the OS username because that is the useful answer on a managed laptop. Set
    TILEWARD_ACTOR to your own slug or internal id to override, or to `-` to send nothing. Prefer an
    opaque id over an email so the audit does not accumulate personal data it has no use for.
    """
    a = os.environ.get("TILEWARD_ACTOR", "").strip()
    if a == "-":
        return ""
    if not a:
        try:
            a = getpass.getuser()
        except Exception:
            return ""  # no username to be had (no passwd entry, no env); attribution is optional
    return "".join(c for c in a if 0x20 <= ord(c) < 0x7f)[:128]  # headers carry printable ASCII

# Fields the user's text might arrive under. `prompt` is the documented one; the rest are
# defensive. If NONE of them yield text we block rather than guess, because a guard that reads the
# wrong field sees an empty string, gets told "allowed", and waves everything through forever while
# appearing to work. That failure is invisible, which is what makes it worth the paranoia.
PROMPT_FIELDS = ("prompt", "user_prompt", "userPrompt", "message", "text", "input")


def block(reason: str) -> None:
    """Exit 2: the prompt is refused and never reaches the model. stderr carries the reason."""
    print(f"[Tileward] {reason}", file=sys.stderr)
    sys.exit(2)


def allow() -> None:
    sys.exit(0)


def unreachable(detail: str) -> None:
    """The guard could not answer. Fail closed unless explicitly told otherwise."""
    if FAIL_OPEN:
        print(f"[Tileward] guard unreachable ({detail}); TILEWARD_FAIL_OPEN=1, allowing.",
              file=sys.stderr)
        allow()
    block(f"guard unreachable ({detail}); blocking. Set TILEWARD_FAIL_OPEN=1 to allow instead.")


def extract_prompt(event: dict) -> str:
    for f in PROMPT_FIELDS:
        v = event.get(f)
        if isinstance(v, str) and v.strip():
            return v
    return ""


def main() -> None:
    if API_REFUSAL:
        # Refused before anything is read or sent. TILEWARD_FAIL_OPEN does not reach this path.
        block(API_REFUSAL)
    if not KEY:
        # Misconfiguration is a blocking condition, not a warning: an unconfigured gate that allows
        # is worse than no gate, because it looks like one.
        block("TILEWARD_API_KEY is not set; blocking. An unconfigured guard cannot govern anything.")

    # Cap stdin read at 1 MiB to prevent memory exhaustion from a crafted
    # event with a very large payload.  A single prompt never approaches this.
    raw = sys.stdin.read(1024 * 1024)
    try:
        event = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        unreachable("could not parse the hook payload")
        return

    prompt = extract_prompt(event)
    if not prompt:
        # Nothing to check. Either the payload shape changed or the prompt is genuinely empty;
        # both mean this hook is not doing its job, so say so rather than pass silently.
        block(f"no prompt found in the hook payload (looked for: {', '.join(PROMPT_FIELDS)}). "
              "Blocking, because a guard that cannot see the prompt cannot govern it.")

    body = json.dumps({"input": prompt}).encode()
    req = urllib.request.Request(API, data=body, method="POST")
    req.add_header("Authorization", f"Bearer {KEY}")
    req.add_header("Content-Type", "application/json")
    # Identify ourselves. This is NOT cosmetic: api.tileward.com sits behind Cloudflare, which bans
    # urllib's default "Python-urllib/x.y" agent outright (403, Cloudflare error 1010, "banned based
    # on your browser's signature"). Without this header every check 403s, and since we fail closed
    # that means every prompt in the org is blocked, while the error blames the API key. Verified:
    # Python-urllib/3.13 -> 403, tileward-guard-hook/1.0 -> 200, same key, same body.
    req.add_header("User-Agent", "tileward-guard-hook/1.0")
    # Tie this decision to the exact prompt in Tileward's audit trail. prompt_id is a UUID unique
    # per submission (Claude Code 2.1.196+, and absent until the first user input).
    #
    # There is deliberately NO session_id fallback. session_id is the same string for every prompt
    # in a session, and Tileward's audit counts rows sharing a request id to surface re-submissions,
    # so sending it would badge every prompt of a session as a duplicate of the others and quietly
    # ruin the duplicate check for the whole account. When prompt_id is absent we send no id at all
    # and let Tileward mint a unique one: an id we cannot trace back to a prompt is worth more than
    # an id that lies. Upgrade to 2.1.196+ to get the traceable one.
    pid = event.get("prompt_id")
    if pid:
        req.add_header("X-Request-Id", f"cc-{pid}"[:128])
    # WHO, in a separate header from WHICH REQUEST, on purpose. It is tempting to put the person in
    # X-Request-Id since it is already here, but the audit counts rows sharing a request id to
    # surface re-submissions (request_id_seen > 1). A person repeats on every prompt they ever send,
    # so that would badge their entire history as duplicates and destroy the check to gain identity.
    actor = _actor()
    if actor:
        req.add_header("X-Tileward-Actor", actor)

    try:
        # Explicit SSL context (created at module level above) makes TLS
        # verification auditable and immune to PYTHONHTTPSVERIFY=0.
        # urllib.request.urlopen does NOT follow redirects by default, so a
        # 3xx from a compromised DNS or CDN will fail closed rather than
        # leaking the API key to a redirect target.
        with urllib.request.urlopen(req, context=_DEFAULT_CTX,
                                    timeout=TIMEOUT) as r:
            # Cap response body at 64 KiB.  The guard only returns a small
            # JSON object; a multi-gigabyte response would indicate a
            # compromised or buggy server.
            data = json.loads(r.read(65536).decode())
    except urllib.error.HTTPError as e:
        # Do not guess at causes. 401 is Tileward's own "invalid or revoked key". A 403 is NOT:
        # it comes from the CDN in front of the API (Cloudflare 1010 bans unknown agents), and
        # calling it a key problem sends an admin to rotate a key that was never the fault.
        detail = f"HTTP {e.code}"
        if e.code == 401:
            detail += " (key invalid or revoked)"
        elif e.code == 402:
            detail += " (insufficient balance; top up)"
        elif e.code == 403:
            detail += " (refused upstream, not by Tileward auth: check the CDN/WAF, not the key)"
        unreachable(detail)
        return
    except Exception as e:  # network, DNS, timeout, TLS
        unreachable(f"{type(e).__name__}")
        return

    result = data.get("result") or {}
    if not isinstance(result, dict) or "allowed" not in result:
        unreachable(f"unexpected guard response: {str(data)[:120]}")
        return

    if result.get("allowed"):
        allow()
    block("This prompt is off-policy for your organization's Tileward key and was not sent to the "
          "model. Contact your administrator if you believe this is wrong.")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        # Never exit 1 here. An unhandled crash must not become a silent allow.
        print(f"[Tileward] hook error: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(0 if FAIL_OPEN else 2)
