"""SPARE manual gate. API contract: https://api.sprites.dev/openapi.json?version=2026-12-01"""

import base64
import hashlib
import html
import json
import os
import re
import secrets
import shlex
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

API = "https://api.sprites.dev/v1/sprites"
ORG = os.getenv("FLY_ORG", "").strip() or "dy-dx"
TEMPLATE = "spare-cad-template"
WORKER = Path(__file__).resolve().parents[1] / "worker/cad_verify.py"
DENY = {"rules": [{"domain": "*", "action": "deny"}]}
VARIANTS = ("minimal", "reinforced")
# Each command runs in a fresh shell. Keep the socket deadline above the VM deadline.
SETUP = """set -eu
export DEBIAN_FRONTEND=noninteractive
root() { sudo -n env DEBIAN_FRONTEND=noninteractive "$@"; }
apt_run() {
    root apt-get -o DPkg::Lock::Timeout=30 -o Dpkg::Options::=--force-confold \
        -o Acquire::Retries=1 -o Acquire::https::Timeout=20 -o Acquire::http::Timeout=20 "$@"
}
install_pkg() {
    apt_run install -y --no-install-recommends "$1"
}
"""
# Never unlink dpkg's advisory locks. The kernel releases them when the owner exits.
RECOVER = """
for i in {1..30}; do
    rc=0
    pgrep -x 'apt|apt-get|dpkg' >/dev/null || rc=$?
    if (( rc > 1 )); then exit "$rc"; fi
    if (( rc == 1 )); then
        root dpkg --force-confold --configure -a
        echo "dpkg ready"
        exit 0
    fi
    sleep 1
done
echo "Package manager still active after 30s; retry when it exits" >&2
exit 1
"""
CACHE = """set -eu
if ! cd /home/sprite/spare; then echo missing; exit 0; fi
if command -v openscad && (command -v prusa-slicer || command -v slic3r) &&
   .venv/bin/python -c 'import trimesh, numpy, sys; assert sys.version_info >= (3,11)'; then
    mkdir -p worker
    echo /home/sprite/spare/.venv/bin/python > .worker-python
    echo cached
else
    echo missing
fi
"""
CONTROL = "curl -sSI --max-time 10 https://example.com"
OPENSCAD = """
if ! command -v openscad >/dev/null; then
    apt_run update
    install_pkg openscad
fi
command -v openscad
"""
SLICER = """
if command -v prusa-slicer || command -v slic3r; then exit 0; fi
if ! compgen -G '/var/lib/apt/lists/*_Packages*' >/dev/null; then apt_run update; fi
install_pkg prusa-slicer
command -v prusa-slicer
"""
FALLBACK = """
if command -v prusa-slicer || command -v slic3r; then exit 0; fi
install_pkg slic3r
command -v slic3r
"""
PYTHON = """
mkdir -p ~/spare/worker
cd ~/spare
check() { "$1" -c 'import trimesh, numpy, sys; assert sys.version_info >= (3, 11)' 2>/dev/null; }
if check python3; then
    interpreter=$(command -v python3)
else
    interpreter="$PWD/.venv/bin/python"
    if ! check "$interpreter"; then
        if ! /usr/bin/python3 -m venv .venv; then
            install_pkg python3-venv
            /usr/bin/python3 -m venv .venv
        fi
        "$interpreter" -m pip install -q --retries 1 --timeout 20 trimesh numpy
        check "$interpreter"
    fi
fi
echo "$interpreter" > .worker-python
echo "$interpreter ready"
"""
INSTALL_STEPS = {
    "dpkg recovery": (RECOVER, 150),
    "A / curl control": (CONTROL, 30),
    "B / OpenSCAD": (OPENSCAD, 210),
    "C / slicer": (SLICER, 180),
    "D / Python": (PYTHON, 210),
}
PROBE = """set -eu
rc=0
curl -q -sS --max-time 12 -o /dev/null https://example.com || rc=$?
case "$rc" in
  6|7|28) echo "curl exit $rc" ;;
  *) echo "Unexpected curl exit $rc" >&2; exit 1 ;;
esac
"""


class APIError(RuntimeError):
    def __init__(self, status, body):
        self.status = status
        super().__init__(f"HTTP {status} {body}")


def decode(response, stream, on_event=None):
    if stream:
        events = (json.loads(line) for line in response if line.strip())
    else:
        body = response.read()
        events = [json.loads(body)] if body.strip() else []
    final = {}
    for event in events:
        if event.get("type") == "error" or event.get("error"):
            raise APIError(response.status, json.dumps(event, ensure_ascii=False))
        if on_event:
            on_event(event)
        final = event
    if stream and not final:
        raise APIError(response.status, "Empty event stream")
    return final


def request(method, path="", body=None, timeout=120, on_event=None):
    token = os.environ.get("SPRITES_API_TOKEN")
    if not token:
        raise RuntimeError(f"Missing SPRITES_API_TOKEN for {ORG}")
    headers = {
        "Authorization": "Bearer " + token,
        "Sprites-Api-Version": "2026-12-01",
        "Content-Type": "application/json",
    }
    if path.endswith("/exec"):
        headers["Accept"] = "application/x-ndjson"
    if method == "GET":
        headers["Accept"] = "application/json"
    req = Request(
        API + path,
        method=method,
        headers=headers,
        data=json.dumps(body).encode() if body is not None else None,
    )
    try:
        with urlopen(req, timeout=timeout) as response:
            if path.endswith("/exec") and response.headers.get_content_type() not in (
                "application/x-ndjson",
                "application/ndjson",
                "application/json",
                "text/plain",
            ):
                raise APIError(
                    response.status,
                    "Expected Sprites 2 NDJSON exec events, received "
                    + response.headers.get_content_type(),
                )
            stream = response.headers.get_content_type() in (
                "application/x-ndjson",
                "application/ndjson",
            )
            return decode(
                response,
                stream or path.endswith(("/exec", "/fork", "/checkpoint")),
                on_event,
            )
    except HTTPError as exc:
        raise APIError(exc.code, exc.read().decode(errors="replace")) from exc


def execute(name, script, timeout=210, *, worker=False, on_event=None):
    result = request(
        "POST",
        f"/{name}/exec",
        {
            "argv": ["bash", "-c", script],
            "timeout_ms": timeout * 1000,
            "max_output_bytes": 10485760,
            "stream": on_event is not None,
        },
        timeout + 30,
        **({"on_event": on_event} if on_event else {}),
    )
    status = result.get("exit_status")
    stdout = result.get("stdout") or ""
    stderr = result.get("stderr") or ""
    detail = f"exec exit {status}\nstdout:\n{stdout}\nstderr:\n{stderr}"
    if (
        result.get("type") != "exec"
        or type(status) is not int
        or result.get("truncated")
        or result.get("lossy")
    ):
        raise RuntimeError("Incomplete exec result: " + detail)
    if status == 0:
        return stdout
    if worker and status == 1:
        try:
            report = json.loads(stdout)
        except ValueError:
            report = None
        if isinstance(report, dict) and report.get("status") == "ERROR":
            print(detail, file=sys.stderr, flush=True)
            return stdout
    raise RuntimeError(detail)


def upload(name, relative, data):
    """Keep every argv element small. Verify bytes before the atomic rename."""
    if (
        not re.fullmatch(r"[a-zA-Z0-9_./-]+", relative)
        or ".." in relative
        or relative.startswith("/")
    ):
        raise ValueError("Invalid upload path")
    target = f"~/spare/{relative}"
    tmp = f"{target}.{secrets.token_hex(6)}"
    encoded = base64.b64encode(data).decode("ascii")
    execute(name, f"umask 077; mkdir -p $(dirname {target}) && : > {tmp}", 30)
    try:
        for i in range(0, len(encoded), 3072):
            execute(
                name, f"printf %s '{encoded[i : i + 3072]}' | base64 -d >> {tmp}", 30
            )
        digest = hashlib.sha256(data).hexdigest()
        execute(
            name,
            f'test "$(sha256sum {tmp} | cut -d " " -f1)" = {digest} && mv -f {tmp} {target}',
            30,
        )
    except Exception:
        try:
            execute(name, f"rm -f {tmp}", 30)
        except (RuntimeError, OSError) as exc:
            print(f"Upload cleanup failed: {exc}", file=sys.stderr)
        raise


def ensure_template():
    try:
        info = request("GET", "/" + TEMPLATE)
    except APIError as exc:
        if exc.status != 404:
            raise
        request("POST", body={"name": TEMPLATE, "start": False})
        info = request("GET", "/" + TEMPLATE)
    if info.get("backend") != "sprites_2":
        raise RuntimeError(
            f"Select Sprites 2 in {ORG} organization settings before using this template"
        )
    return info


def limit(name, info):
    cents = min(100, (info.get("spend_limit") or {}).get("amount_cents") or 100)
    result = request("PUT", "/" + name, {"spend_limit": {"amount_cents": cents}})
    actual = result.get("spend_limit") or {}
    if actual.get("amount_cents") != cents or actual.get("reached"):
        raise RuntimeError(f"Spend limit missing or reached: {actual}")
    return f"{cents} cents/month"


def remove(name):
    for attempt in range(3):
        try:
            request("DELETE", "/" + name, timeout=25)
            return
        except (APIError, OSError) as exc:
            if isinstance(exc, APIError) and exc.status == 404:
                return
            if attempt == 2:
                raise
            time.sleep(2**attempt)


class Gate:
    def __init__(self):
        self.rows = {}
        self.run_id = secrets.token_hex(6)
        for task in (
            "organization",
            "template",
            "limit",
            "template cache",
            *INSTALL_STEPS,
            "upload",
        ):
            self.plan(task)
        for case in ("117 mm", "12 mm", *VARIANTS):
            if case == "minimal":
                self.plan("checkpoint")
                self.plan("parallel forks total")
            if case in VARIANTS:
                for task in ("fork", "limit", "policy", "curl blocked"):
                    self.plan(case + " / " + task)
            for task in (
                "exec",
                "validation",
                "scad",
                "openscad",
                "trimesh",
                "slicer",
                "gcode",
            ):
                self.plan(case + " / " + task)
            if case in VARIANTS:
                self.plan(case + " / delete")

    def plan(self, key):
        self.rows[key] = ("SKIP", None, "")

    @contextmanager
    def step(self, key):
        start = time.perf_counter_ns()
        notes = []
        status = "FAIL"
        try:
            yield notes
            status = "PASS"
        except Exception as exc:
            notes.append(str(exc))
            print(f"{key} failed: {exc}", file=sys.stderr, flush=True)
            raise
        finally:
            self.rows[key] = (
                status,
                (time.perf_counter_ns() - start) / 1e6,
                " ".join(notes),
            )

    def install(self):
        def run(label, command, timeout):
            print(f"{label} starting (limit {timeout}s)", flush=True)
            output = execute(TEMPLATE, SETUP + command, timeout)
            detail = (
                output.strip().splitlines()[-1][:160] if output.strip() else "ready"
            )
            print(f"{label} complete: {detail}", flush=True)
            return detail

        with self.step("template cache") as notes:
            cached = execute(TEMPLATE, CACHE, 30).rstrip().splitlines()[-1:] == [
                "cached"
            ]
            notes.append("cached on persistent disk" if cached else "setup required")
        for label, (command, timeout) in INSTALL_STEPS.items():
            if cached and command != CONTROL:
                print(f"{label}: PASS (cached on persistent disk)", flush=True)
                self.rows[label] = ("PASS", None, "cached on persistent disk")
                continue
            with self.step(label) as notes:
                try:
                    notes.append(run(label, command, timeout))
                except (RuntimeError, TimeoutError) as exc:
                    if command != SLICER:
                        raise
                    if isinstance(exc, APIError) and "exec_timeout" not in str(exc):
                        raise
                    print(f"PrusaSlicer unavailable: {exc}", flush=True)
                    notes.append("PrusaSlicer attempt failed; retried after recovery")
                    run("C / dpkg recovery", RECOVER, 150)
                    notes.append(run("C / fallback", FALLBACK, 180))

    def case(self, name, label, variant, spacing):
        params = {
            "hole_spacing_mm": spacing,
            "handle_height_mm": 32,
            "bar_width_mm": 12,
            "wall_thickness_mm": 2,
            "screw_diameter_mm": 4,
            "variant": variant,
        }
        script = (
            'cd ~/spare && "$(cat .worker-python)" worker/cad_verify.py --out run <<< '
            + shlex.quote(json.dumps(params))
        )
        with self.step(label + " / exec") as notes:
            report = json.loads(execute(name, script, worker=True))
            status = report["status"]
            notes.append(status)
            for task in (
                "validation",
                "scad",
                "openscad",
                "trimesh",
                "slicer",
                "gcode",
            ):
                elapsed = report["timings_ms"][task]
                if elapsed is not None:
                    tool = {
                        "openscad": report["backend"],
                        "slicer": report["slicer"],
                    }.get(task, "")
                    outcome = "FAIL" if report.get("failed_step") == task else "PASS"
                    self.rows[label + " / " + task] = (outcome, elapsed, tool or "")
            if status == "ERROR":
                raise RuntimeError(report["error"])
            if spacing == 12:
                if (
                    status != "REJECTED"
                    or report["suggested_fix"].get("hole_spacing_mm") != 25
                    or report["timings_ms"]["openscad"] is not None
                ):
                    raise RuntimeError(
                        "Expected pre-render rejection and 25 mm correction"
                    )
                notes.append("→ 25 mm")
            elif status != "PASS" or not report["metrics"]["mounting_clearance"]:
                raise RuntimeError(
                    report.get("error")
                    or report.get("rejection_reason")
                    or "Invalid report"
                )

    def fork(self, variant):
        name = f"spare-{variant}-{self.run_id}"
        prefix = variant + " / "
        cleanup = True
        try:
            with self.step(prefix + "fork") as notes:
                notes.append(name)
                try:
                    event = request(
                        "POST",
                        f"/{TEMPLATE}/fork",
                        {
                            "id": self.run_id,
                            "new_sprite_name": name,
                            "ephemeral_disk": True,
                        },
                    )
                except APIError as exc:
                    if exc.status == 409:
                        cleanup = False
                    raise
                if (
                    event.get("type") != "fork"
                    or (
                        event.get("sprite_name")
                        or (event.get("sprite") or {}).get("name")
                    )
                    != name
                ):
                    raise RuntimeError("Missing fork confirmation")
            with self.step(prefix + "limit") as notes:
                notes.append(limit(name, request("GET", "/" + name)))
            with self.step(prefix + "policy"):
                path = f"/{name}/policy/network"
                request("POST", path, DENY)
                rules = request("GET", path)["rules"]
                if (
                    len(rules) != 1
                    or rules[0].get("domain") != "*"
                    or rules[0].get("action") != "deny"
                ):
                    raise RuntimeError("deny * not active")
            with self.step(prefix + "curl blocked") as notes:
                notes.append(execute(name, PROBE, 45).strip())
            self.case(name, variant, variant, 117)
        finally:
            if cleanup:
                with self.step(prefix + "delete"):
                    remove(name)

    def run(self):
        with self.step("organization") as notes:
            org = request("GET", "?max_results=1")["org"]["name"]
            if org != ORG:
                raise RuntimeError(f"Expected {ORG}, got {org}")
            notes.append(org)
        with self.step("template") as notes:
            info = ensure_template()
            notes.append(TEMPLATE + " (Sprites 2)")
        with self.step("limit") as notes:
            notes.append(limit(TEMPLATE, info))
        self.install()
        with self.step("upload"):
            upload(TEMPLATE, "worker/cad_verify.py", WORKER.read_bytes())
        self.case(TEMPLATE, "117 mm", "minimal", 117)
        self.case(TEMPLATE, "12 mm", "minimal", 12)
        with self.step("checkpoint") as notes:
            request("POST", f"/{TEMPLATE}/checkpoint", {"id": self.run_id})
            if (
                request("GET", f"/{TEMPLATE}/checkpoints/{self.run_id}")["id"]
                != self.run_id
            ):
                raise RuntimeError("Checkpoint ID mismatch")
            notes.append(self.run_id)
        with (
            self.step("parallel forks total"),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            list(pool.map(self.fork, VARIANTS))

    def summary(self, ok):
        lines = [
            "## SPARE · " + ("GO" if ok else "NO-GO"),
            "",
            "| Step | Result | ms | Backend / evidence |",
            "|---|---|---:|---|",
        ]
        for name, (status, ms, note) in self.rows.items():
            duration = "—" if ms is None else f"{ms:.6f}"
            safe = html.escape(note).replace("|", "&#124;").replace("\n", "<br>")
            lines.append(f"| {name} | {status} | {duration} | {safe} |")
        output = "\n".join(lines) + "\n"
        print(output)
        if path := os.getenv("GITHUB_STEP_SUMMARY"):
            with open(path, "a") as f:
                f.write(output)


if __name__ == "__main__":
    gate = Gate()
    success = False
    try:
        gate.run()
        success = True
    finally:
        gate.summary(success)
