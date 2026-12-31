"""Execute only validated jobs. A production failure never switches to local CAD."""

import base64
import gzip
import hashlib
import io
import json
import secrets
import shlex
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from scripts import toolchain_gate as api
from worker import cad_verify as cad

FILES = {
    "report": "verification_report.json",
    "stl": "handle.stl",
    "scad": "handle.scad",
    "gcode": "handle.gcode",
}
MAX_BYTES = 32 * 1024 * 1024


def elapsed(start):
    return (time.perf_counter_ns() - start) / 1e6


def download(name, folder):
    """Use bounded stdout chunks, since Sprites 2 exec truncates collected output."""
    for filename in FILES.values():
        src = "run/" + filename
        info = api.execute(
            name,
            f"cd ~/spare && gzip -c {src} > run/out.gz && stat -c %s run/out.gz && sha256sum {src}",
        )
        size, digest, _ = info.split()
        if not 0 < int(size) <= MAX_BYTES:
            raise RuntimeError("Unexpected artifact size")
        data = bytearray()
        for index in range((int(size) + 599999) // 600000):
            encoded = api.execute(
                name,
                f"cd ~/spare && dd if=run/out.gz bs=600000 skip={index} count=1 status=none | base64 -w0",
            )
            data.extend(base64.b64decode(encoded, validate=True))

        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES or hashlib.sha256(raw).hexdigest() != digest:
            raise RuntimeError("Artifact integrity failure")
        (folder / filename).write_bytes(raw)


@contextmanager
def ephemeral(checkpoint, timings, notify):
    name = "spare-worker-" + secrets.token_hex(10)
    cleanup = True
    start = time.perf_counter_ns()
    notify("fork")
    try:
        try:
            event = api.request(
                "POST",
                f"/{api.TEMPLATE}/fork",
                {"id": checkpoint, "new_sprite_name": name, "ephemeral_disk": True},
            )
        except api.APIError as exc:
            if exc.status == 409:
                cleanup = False
            raise
        if (
            event.get("type") != "fork"
            or (event.get("sprite_name") or (event.get("sprite") or {}).get("name"))
            != name
        ):
            raise RuntimeError("Fork not confirmed")
        timings["fork_ms"] = elapsed(start)
        start = time.perf_counter_ns()
        info = api.request("GET", "/" + name)
        api.limit(name, info)
        timings["limit_ms"] = elapsed(start)
        start = time.perf_counter_ns()
        path = f"/{name}/policy/network"
        api.request("POST", path, api.DENY)
        rules = api.request("GET", path)["rules"]
        if (
            len(rules) != 1
            or rules[0].get("domain") != "*"
            or rules[0].get("action") != "deny"
        ):
            raise RuntimeError("Policy verification failed")
        api.execute(name, api.PROBE, 45)
        timings["policy_ms"] = elapsed(start)
        notify("deny *")
        yield name
    finally:
        if cleanup:
            start = time.perf_counter_ns()
            api.remove(name)
            timings["delete_ms"] = elapsed(start)


def remote(params, folder, checkpoint, timings, notify):
    with ephemeral(checkpoint, timings, notify) as name:
        buf = ""

        def progress(event):
            nonlocal buf
            if event.get("type") == "stderr":
                buf += event.get("data", "")
                while "\n" in buf:
                    stage, buf = buf.split("\n", 1)
                    if stage in cad.STEPS:
                        notify(stage)

        script = (
            'cd ~/spare && "$(cat .worker-python)" worker/cad_verify.py --progress --out run <<< '
            + shlex.quote(json.dumps(params))
        )
        start = time.perf_counter_ns()
        result = json.loads(api.execute(name, script, worker=True, on_event=progress))
        timings["exec_ms"] = elapsed(start)
        if result["status"] == "PASS":
            notify("artifacts")
            download(name, folder)
            if (
                json.loads((folder / FILES["report"]).read_bytes()) != result
                or result["parameters"] != params
            ):
                raise RuntimeError("Worker report mismatch")
        return result


def run(params, root, mode, checkpoint, emit):
    start = time.perf_counter_ns()
    if mode not in ("local", "sprites"):
        raise ValueError("Invalid execution mode")
    emit("feasibility", {})
    jobs = []
    results = []
    for variant in cad.VARIANTS:
        p = cad.dimensions({**params, "variant": variant})
        diagnosis = cad.feasibility(p)
        if diagnosis["rejection_reason"]:
            results.append({"variant": variant, "status": "REJECTED", **diagnosis})
        else:
            jobs.append(p)
    if (
        jobs
        and mode == "sprites"
        and (
            not checkpoint
            or api.request("GET", "?max_results=1")["org"]["name"] != api.ORG
        )
    ):
        raise RuntimeError("Missing checkpoint or organization mismatch")

    def candidate(p):
        variant = p["variant"]
        folder = root / variant
        folder.mkdir(parents=True)
        timings = dict.fromkeys(
            ("fork_ms", "policy_ms", "openscad_ms", "trimesh_ms", "slicer_ms")
        )
        t = time.perf_counter_ns()
        out = {"variant": variant, "timings": timings}

        def notify(stage):
            emit(stage, {"variant": variant})

        try:
            if mode == "local":
                report = cad.verify(json.dumps(p), folder, notify)
            else:
                report = remote(p, folder, checkpoint, timings, notify)
            timings.update(
                {k + "_ms": v for k, v in report["timings_ms"].items() if k != "total"}
            )
            out["status"] = report["status"]
            if report["status"] == "PASS":
                m = report["metrics"]
                out.update(
                    filament_g=m["filament_g"],
                    estimated_time_s=m["estimated_time_s"],
                    backend=report["backend"],
                )
            else:
                out.update(
                    {
                        k: report.get(k)
                        for k in (
                            "rejection_reason",
                            "suggested_fix",
                            "interference_zones",
                            "failed_step",
                        )
                    }
                )
        except (
            RuntimeError,
            OSError,
            ValueError,
            LookupError,
            TypeError,
            EOFError,
        ) as exc:
            out.update(
                status="ERROR",
                failure=type(exc).__name__,
                http_status=getattr(exc, "status", None),
            )
        timings["total_ms"] = elapsed(t)
        emit("candidate", out)
        return out

    with ThreadPoolExecutor(max_workers=3) as pool:
        results.extend(pool.map(candidate, jobs))
    passed = [r for r in results if r["status"] == "PASS"]
    summary = {
        "candidates": results,
        "total_ms": elapsed(start),
        "execution_mode": mode,
    }
    if not passed:
        return {
            **summary,
            "status": "ERROR" if jobs else "REJECTED",
            "diagnostics": results,
        }
    best = min(
        passed,
        key=lambda r: (round(r["filament_g"], 2), r["estimated_time_s"], r["variant"]),
    )
    winner = best["variant"]
    emit("winner", best)
    for filename in FILES.values():
        shutil.move(root / winner / filename, root / filename)
    return {**summary, "status": "PASS", "winner": winner}
