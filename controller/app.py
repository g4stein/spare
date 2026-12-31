"""One Uvicorn process per controller. Only trusted server configuration selects local mode."""

import hashlib
import json
import os
import queue
import re
import secrets
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    StreamingResponse,
)
from pydantic import BaseModel, ConfigDict, Field

from controller import orchestrator as orch
from controller.box_connector import Box
from controller.store import Store
from worker import cad_verify as cad

DEFAULT_ROOT = Path("/home/sprite/spare/data")
PRINTER = r"^[A-Za-z0-9_ -]{1,48}$"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class Design(Input):
    family: Literal["drawer_handle", "adjustment_knob", "cable_clip"] = "drawer_handle"
    parameters: dict[str, int | float] = Field(max_length=8, strict=True)
    printer: str = Field(default="default", pattern=PRINTER)


class Feedback(Input):
    project_id: str = Field(pattern="^[0-9a-f]{32}$")
    error_mm: float = Field(
        ge=-2, le=2, description="Positive for tight, negative for loose. Diametral mm."
    )
    first_pass: bool


class Revision(Input):
    delta_mm: float | None = Field(default=None, ge=-100, le=100)
    field: str | None = Field(default=None, max_length=40)
    instruction: str | None = Field(default=None, max_length=100)


def revise_parameters(project, change):
    p = project["parameters"].copy()
    default = {
        "drawer_handle": "hole_spacing_mm",
        "adjustment_knob": "outer_diameter_mm",
        "cable_clip": "cable_diameter_mm",
    }[project["family"]]
    key = change.field or default
    if key not in p or not key.endswith("_mm"):
        raise HTTPException(422, "Select an existing millimetre dimension")
    delta = change.delta_mm
    if delta is None:
        match = re.fullmatch(
            r"(?:make this part )?([+-]?\d+(?:\.\d+)?)\s*mm(?: (wider|narrower))?[.!]?",
            (change.instruction or "").strip(),
            re.IGNORECASE,
        )
        if not match:
            raise HTTPException(422, "Use delta_mm or an instruction such as +20mm")
        delta = float(match[1])
        if (match[2] or "").lower() == "narrower":
            delta = -abs(delta)
    if not 0 < abs(delta) <= 100:
        raise HTTPException(422, "Delta must be nonzero and within 100 mm")
    p[key] = round(p[key] + delta, 4)
    return p


def create_app(root=None, box=None):
    mode = os.getenv("SPARE_EXEC_MODE", "sprites")
    if mode not in ("sprites", "local"):
        raise ValueError("SPARE_EXEC_MODE must be sprites or local")
    checkpoint = os.getenv("SPARE_TEMPLATE_CHECKPOINT")
    daily = max(1, min(20, int(os.getenv("SPARE_DAILY_RUNS", "6"))))
    store = Store(Path(root or os.getenv("SPARE_DATA_DIR", DEFAULT_ROOT)))
    box = box or Box()
    slot = threading.BoundedSemaphore(1)
    app = FastAPI(title="SPARE", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def session(request, call_next):
        sid = request.cookies.get("spare", "")
        new = not re.fullmatch("[a-f0-9]{64}", sid)
        if new:
            sid = secrets.token_hex(32)
        request.state.owner = hashlib.sha256(sid.encode()).hexdigest()
        if request.method == "POST" and (
            not request.headers.get("content-length", "").isdigit()
            or int(request.headers["content-length"]) > 8192
        ):
            return JSONResponse(
                {"execution_mode": mode, "detail": "Body length required, max 8192"},
                413,
                headers={"X-SPARE-Execution-Mode": mode},
            )
        response = await call_next(request)
        response.headers["X-SPARE-Execution-Mode"] = mode
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if new:
            response.set_cookie(
                "spare",
                sid,
                httponly=True,
                secure=mode == "sprites",
                samesite="strict",
                max_age=31536000,
            )
        return response

    def get(request, uid):
        project = store.project(request.state.owner, uid)
        if not project:
            raise HTTPException(404, "No such project")
        return project

    @app.get("/", response_class=HTMLResponse)
    def index():
        return f'<!doctype html><title>SPARE</title><h1>SPARE</h1><p>Parametric CAD service · {mode}</p><a href="/api/health">Service health</a>'

    @app.get("/api/health")
    def health(request: Request, printer: str | None = None):
        return {
            "execution_mode": mode,
            "sprite": os.getenv("SPRITE_NAME") if mode == "sprites" else None,
            "template_checkpoint": checkpoint,
            "box": box.status(),
            "printer_profile": store.profile(request.state.owner, printer),
            "limits": {
                "per_sprite_monthly_cents": 100,
                "max_workers": 3,
                "daily_runs": daily,
                "hourly_per_ip": 3,
            },
        }

    @app.get("/api/projects")
    def projects(request: Request):
        return {"execution_mode": mode, "projects": store.projects(request.state.owner)}

    @app.get("/api/projects/{uid}")
    def project(request: Request, uid: str):
        return get(request, uid)

    @app.get("/api/projects/{uid}/artifact/{kind}")
    def artifact(
        request: Request, uid: str, kind: Literal["stl", "scad", "report", "gcode"]
    ):
        p = get(request, uid)
        path = store.root / p["id"] / orch.FILES[kind]
        if not path.is_file():
            raise HTTPException(404, "Artifact missing")
        return FileResponse(
            path,
            filename="verification_report.json"
            if kind == "report"
            else f"{p['family']}.{kind}",
            media_type="application/json"
            if kind == "report"
            else "application/octet-stream",
        )

    @app.post("/api/feedback")
    def feedback(request: Request, data: Feedback):
        p = get(request, data.project_id)
        try:
            return {
                "execution_mode": mode,
                "profile": store.feedback(
                    request.state.owner, p, data.error_mm, data.first_pass
                ),
            }
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "Feedback already recorded") from exc

    def reserve(request, params, previous=None):
        try:
            for variant in cad.VARIANTS:
                cad.dimensions({**params, "variant": variant})
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        if not slot.acquire(blocking=False):
            raise HTTPException(429, "Design already running")
        try:
            if previous and store.has_revision(request.state.owner, previous["id"]):
                raise HTTPException(409, "Revise the newest version")
            # Fly overwrites Fly-Client-IP at the edge. Never trust X-Forwarded-For.
            ip = (
                request.headers.get("fly-client-ip") if mode == "sprites" else None
            ) or request.client.host
            if not store.admit(hashlib.sha256(ip.encode()).hexdigest(), daily):
                raise HTTPException(429, "Demo run allowance reached")
        except Exception:
            slot.release()
            raise

    def build(owner, params, printer, emit, previous=None, change=None):
        uid = secrets.token_hex(16)
        root = store.root / uid
        saved = False
        try:
            prior = previous["box"] if previous else None
            source = "database"
            if prior and prior.get("saved"):
                try:
                    old = box.prior(prior)
                    if old is not None:
                        if {k: old[k] for k in previous["parameters"]} != previous[
                            "parameters"
                        ]:
                            raise ValueError("Mismatched Box source")
                        base = {
                            **previous,
                            "parameters": {k: old[k] for k in previous["parameters"]},
                        }
                        params = {
                            "family": previous["family"],
                            **revise_parameters(base, change),
                        }
                        source = "box"
                    else:
                        source = "box metadata + database"
                except ValueError:
                    raise HTTPException(409, "Box version mismatch") from None
                except (httpx.HTTPError, LookupError, OSError) as exc:
                    emit("box_read_error", Box.error(exc))
            result = orch.run(params, root, mode, checkpoint, emit)
            if result["status"] != "PASS":
                return result
            emit("box_archive", {})
            lineage = previous["lineage"] if previous else uid
            archive = box.archive(lineage, root, prior)
            project = {
                **result,
                "id": uid,
                "lineage": lineage,
                "revision": previous["revision"] + 1 if previous else 1,
                "parent": previous["id"] if previous else None,
                "family": params["family"],
                "parameters": {k: v for k, v in params.items() if k != "family"},
                "printer": printer,
                "box": archive,
                "revision_source": source if previous else None,
            }
            store.save(owner, project)
            saved = True
            return project
        finally:
            if saved:
                for v in cad.VARIANTS:
                    shutil.rmtree(root / v, ignore_errors=True)
            else:
                shutil.rmtree(root, ignore_errors=True)
            slot.release()

    @app.post("/api/design/stream")
    def design(request: Request, data: Design):
        owner = request.state.owner
        if set(data.parameters) - set(cad.FAMILY_FIELDS[data.family]):
            raise HTTPException(422, "Unknown parameter")
        params = {
            "family": data.family,
            "tolerance_mm": store.profile(owner, data.printer)["tolerance_mm"],
            **data.parameters,
        }
        reserve(request, params)
        messages = queue.Queue()

        def emit(stage, fields):
            messages.put({"stage": stage, "execution_mode": mode, **fields})

        def work():
            try:
                emit("complete", build(owner, params, data.printer, emit))
            except Exception as exc:  # noqa: BLE001 - close SSE without leaking provider responses
                emit("error", {"status": "ERROR", "reason": type(exc).__name__})
            finally:
                messages.put(None)

        # Disconnecting the browser must not interrupt the worker deletion path.
        try:
            threading.Thread(target=work, daemon=False).start()
        except RuntimeError:
            slot.release()
            raise

        def events():
            while True:
                try:
                    item = messages.get(timeout=10)
                except queue.Empty:
                    yield ": keepalive\n\n"
                    continue
                if item is None:
                    break
                yield "data: " + json.dumps(item) + "\n\n"

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    @app.post("/api/projects/{uid}/revise")
    def revise(request: Request, uid: str, data: Revision):
        previous = get(request, uid)
        params = {"family": previous["family"], **revise_parameters(previous, data)}
        reserve(request, params, previous)
        return build(
            request.state.owner,
            params,
            previous["printer"],
            lambda *_: None,
            previous,
            data,
        )

    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_app(), host="0.0.0.0", port=8080, proxy_headers=False)
