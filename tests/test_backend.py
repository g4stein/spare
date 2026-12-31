import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from controller import orchestrator as orch
from controller.app import create_app
from controller.box_connector import GATEWAY, Box
from controller.store import Store
from scripts import deploy_spare
from scripts import toolchain_gate as api
from worker import cad_verify as cad

KNOB = {
    "shaft_diameter_mm": 6,
    "d_flat_depth_mm": 1,
    "knob_height_mm": 10,
    "outer_diameter_mm": 22,
    "knurl_count": 12,
}
CLIP = {
    "slot_count": 2,
    "wall_thickness_mm": 2,
    "desk_thickness_mm": 12,
    "cable_diameter_mm": 5,
}
REAL = pytest.mark.skipif(
    not shutil.which("openscad")
    or not (shutil.which("prusa-slicer") or shutil.which("slic3r")),
    reason="CAD tools required",
)


@pytest.mark.parametrize(
    "family,params,bad",
    [
        ("adjustment_knob", KNOB, {"outer_diameter_mm": 6}),
        ("adjustment_knob", KNOB, {"d_flat_depth_mm": 5}),
        ("adjustment_knob", KNOB, {"knurl_count": 48}),
        ("cable_clip", CLIP, {"slot_count": 0}),
        ("cable_clip", CLIP, {"wall_thickness_mm": 1}),
        ("cable_clip", CLIP, {"desk_thickness_mm": -1}),
    ],
)
def test_physical_rejections(family, params, bad, tmp_path):
    p = {"family": family, "variant": "minimal", **params, **bad}
    r = cad.verify(json.dumps(p), tmp_path)
    assert r["status"] == "REJECTED" and r["interference_zones"] and r["suggested_fix"]
    assert not (tmp_path / "handle.stl").exists()
    assert not cad.feasibility(cad.dimensions({**p, **r["suggested_fix"]}))[
        "rejection_reason"
    ]


@REAL
@pytest.mark.parametrize("variant", cad.VARIANTS)
@pytest.mark.parametrize(
    "family,params", [("adjustment_knob", KNOB), ("cable_clip", CLIP)]
)
def test_families(tmp_path, family, params, variant):
    r = cad.verify(
        json.dumps({"family": family, "variant": variant, **params}), tmp_path
    )
    assert r["status"] == "PASS", r
    m = r["metrics"]
    assert m["watertight"] and m["bounds_ok"] and m["filament_g"] > 0
    assert 0 < len(m["preview_segments"]) <= 400


class Gateway:
    def __init__(self):
        self.uploads = []
        self.report = None

    def __call__(self, req):
        assert "authorization" not in req.headers
        assert str(req.url).startswith(GATEWAY)
        path = req.url.path
        if path.endswith("/list"):
            return httpx.Response(
                200,
                json={"connections": [{"gateway_base_url": GATEWAY + "box/conn_demo"}]},
            )
        assert "/box/conn_demo/" in path
        if path.endswith("/folders/0"):
            return httpx.Response(200, json={"id": "0"})
        if path.endswith("/folders"):
            if not self.uploads:
                return httpx.Response(201, json={"id": "42"})
            return httpx.Response(
                409,
                json={
                    "context_info": {
                        "conflicts": [
                            {"id": "42", "type": "folder", "name": "SPARE-Parts"}
                        ]
                    }
                },
            )
        if req.method == "POST":
            assert req.content.index(b'name="attributes"') < req.content.index(
                b'name="file"'
            )
            self.uploads.append(path)
            version = 1 if len(self.uploads) <= 3 else 2
            return httpx.Response(
                201,
                json={
                    "entries": [
                        {
                            "id": str((len(self.uploads) - 1) % 3 + 1),
                            "file_version": {"id": str(version)},
                            "etag": str(version),
                        }
                    ]
                },
            )
        if path.endswith("/content"):
            return httpx.Response(200, json=self.report)
        return httpx.Response(200, json={"file_version": {"id": "1"}})


def test_box_errors(tmp_path):
    box = Box(httpx.MockTransport(lambda req: httpx.Response(403)))
    assert box.status()["http_status"] == 403
    assert box.archive("demo", tmp_path)["saved"] is False


def test_profile_persistence(tmp_path):
    s = Store(tmp_path)
    p = {"id": "a", "printer": "pla", "parameters": {"tolerance_mm": 0.25}}
    s.feedback("one", p, 0.3, False)
    s = Store(tmp_path)
    assert s.profile("one", "pla")["tolerance_mm"] == 0.4
    assert s.profile("two", "pla")["tolerance_mm"] == 0.25
    profile = s.feedback(
        "one", {**p, "id": "b", "parameters": {"tolerance_mm": 0.4}}, 0.04, True
    )
    assert profile["absolute_error_reduction_mm"] == 0.26
    assert profile["first_pass_rate"] == 0.5


def stream(client, p):
    r = client.post(
        "/api/design/stream", json={"family": "adjustment_knob", "parameters": p}
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/event-stream")
    return [
        json.loads(line[6:])
        for line in r.text.splitlines()
        if line.startswith("data: ")
    ]


@REAL
def test_api(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARE_EXEC_MODE", "local")
    gateway = Gateway()
    app = create_app(tmp_path, Box(httpx.MockTransport(gateway)))
    with TestClient(app) as c:
        assert c.get("/").status_code == 200
        health = c.get("/api/health").json()
        assert (
            health["box"]["status"] == "connected"
            and health["execution_mode"] == "local"
        )
        events = stream(c, KNOB)
        assert {
            "openscad",
            "trimesh",
            "slicer",
            "winner",
            "box_archive",
            "complete",
        } <= {e["stage"] for e in events}, events
        result = events[-1]
        assert result["box"]["saved"] and len(result["candidates"]) == 3
        uid = result["id"]
        path = "/api/projects/" + uid
        assert c.get("/api/projects").json()["projects"][0]["id"] == uid
        assert c.get(path).json()["revision"] == 1
        for key in orch.FILES:
            response = c.get(path + "/artifact/" + key)
            assert response.status_code == 200 and len(response.content) > 100
            if key == "report":
                gateway.report = response.json()
        assert TestClient(app).get(path).status_code == 404
        feedback = c.post(
            "/api/feedback",
            json={"project_id": uid, "error_mm": 0.3, "first_pass": False},
        )
        assert feedback.json()["profile"]["tolerance_mm"] == 0.4
        rev = c.post(
            path + "/revise", json={"instruction": "Make this part 20mm wider"}
        ).json()
        assert rev["revision"] == 2 and rev["parameters"]["outer_diameter_mm"] == 42, (
            rev
        )
        assert rev["revision_source"] == "box" and rev["box"]["saved"]
        assert gateway.uploads[-1].endswith("/files/3/content")
        bad = stream(c, {**KNOB, "outer_diameter_mm": 6})[-1]
        assert bad["status"] == "REJECTED" and bad["diagnostics"][0]["suggested_fix"]
        assert (
            c.post(
                "/api/design/stream",
                json={"family": "adjustment_knob", "parameters": KNOB},
            ).status_code
            == 429
        )


def test_upload_and_stream(monkeypatch, tmp_path):
    def fake(method, path, body, timeout, **kwargs):
        assert body["argv"][:2] == ["bash", "-c"] and len(body["argv"][2]) < 4096
        subprocess.run(
            body["argv"],
            check=True,
            env={**os.environ, "HOME": str(tmp_path)},
        )
        return {"type": "exec", "exit_status": 0}

    monkeypatch.setattr(api, "request", fake)
    data = api.WORKER.read_bytes()
    api.upload("template", "worker/cad_verify.py", data)
    assert (tmp_path / "spare/worker/cad_verify.py").read_bytes() == data
    events = []
    r = api.decode(
        io.BytesIO(
            b'{"type":"stderr","data":"openscad"}\n{"type":"exec","exit_status":0}\n'
        ),
        True,
        events.append,
    )
    assert len(events) == 2 and r["type"] == "exec"


def test_real_mode_cleanup(tmp_path, monkeypatch):
    calls = []

    def request(method, path, body=None, **kw):
        calls.append((method, path))
        if path.startswith("?"):
            return {"org": {"name": api.ORG}}
        if path.endswith("/fork"):
            assert body["ephemeral_disk"] and body["id"] == "gold"
            return {"type": "fork", "sprite_name": body["new_sprite_name"]}
        if path.endswith("/policy/network"):
            return {"rules": []}
        if method == "PUT":
            return body
        return {}

    monkeypatch.setattr(api, "request", request)
    r = orch.run(
        {"family": "adjustment_knob", **KNOB},
        tmp_path,
        "sprites",
        "gold",
        lambda *_: None,
    )
    assert r["status"] == "ERROR"
    assert len({p for method, p in calls if method == "DELETE"}) == 3
    assert not any(p.endswith("/exec") for _, p in calls)


def test_deployment_separation(monkeypatch):
    monkeypatch.setenv("SPRITES_API_TOKEN", "fake-test-value")
    service = deploy_spare.service("gold", "/home/sprite/spare/releases/gold")
    assert "fake-test-value" not in json.dumps(service)
    assert service["process"]["env"]["SPARE_EXEC_MODE"] == "sprites"
    assert service["endpoint"]["port"] == 8080


def test_remote_download_and_stream(tmp_path, monkeypatch):
    """Serve real /exec shell output using temporary disk and no network."""
    params = cad.dimensions({"family": "adjustment_knob", "variant": "minimal", **KNOB})
    report = {"status": "PASS", "parameters": params}
    run = tmp_path / "spare/run"
    run.mkdir(parents=True)
    for filename in orch.FILES.values():
        (run / filename).write_bytes(os.urandom(610000))
    (run / orch.FILES["report"]).write_text(json.dumps(report))
    output = tmp_path / "files"
    output.mkdir()
    events = []
    deleted = []

    def request(method, path, body=None, **kwargs):
        if path.endswith("/fork"):
            return {"type": "fork", "sprite_name": body["new_sprite_name"]}
        if path.endswith("/policy/network"):
            return api.DENY
        if method == "PUT":
            return body
        if method == "DELETE":
            deleted.append(path)
        return {}

    def execute(name, script, *args, **kwargs):
        if script == api.PROBE:
            return "curl exit 6"
        if kwargs.get("worker"):
            assert "token-for-controller" not in script
            for piece in ["open", "scad\ntrimesh\nslicer\n"]:
                kwargs["on_event"]({"type": "stderr", "data": piece})
            return json.dumps(report)
        return subprocess.check_output(
            ["bash", "-c", script],
            text=True,
            env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
        )

    monkeypatch.setenv("SPRITES_API_TOKEN", "token-for-controller")
    monkeypatch.setattr(api, "execute", execute)
    monkeypatch.setattr(api, "request", request)
    timings = {}
    assert orch.remote(params, output, "gold", timings, events.append) == report
    assert len(deleted) == 1 and events == [
        "fork",
        "deny *",
        "openscad",
        "trimesh",
        "slicer",
        "artifacts",
    ]
    assert all(
        timings[key] >= 0 for key in ("policy_ms", "fork_ms", "exec_ms", "delete_ms")
    )
    for filename in orch.FILES.values():
        assert (output / filename).read_bytes() == (run / filename).read_bytes()


def test_no_forks_for_impossible_design(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "request", lambda *_: pytest.fail("unexpected API call"))
    events = []
    result = orch.run(
        {"family": "cable_clip", **CLIP, "desk_thickness_mm": 0},
        tmp_path,
        "sprites",
        "gold",
        lambda stage, _: events.append(stage),
    )
    assert events == ["feasibility"]
    assert result["status"] == "REJECTED" and len(result["diagnostics"]) == 3


def test_deployment_service_and_health(monkeypatch):
    gate = api.Gate()
    calls = []
    files = {}
    token = "dummy-controller-only"
    monkeypatch.setenv("SPRITES_API_TOKEN", token)
    monkeypatch.setattr(api, "execute", lambda *args: calls.append(args))
    monkeypatch.setattr(
        deploy_spare, "write_file", lambda path, data: files.update({path: data})
    )

    def request(method, path, body=None):
        calls.append((method, path, body))
        if method == "GET":
            return {
                "backend": "sprites_2",
                "url_settings": {"auth": "public"},
                "url": "https://test.sprites.app",
            }
        return body or {}

    monkeypatch.setattr(api, "request", request)

    def health(url, checkpoint):
        assert checkpoint == gate.run_id and url == "https://test.sprites.app"
        return {"box": {"status": "connected"}}

    monkeypatch.setattr(deploy_spare, "verify_health", health)
    deploy_spare.deploy(gate)
    assert token not in str(calls)
    assert sum(data == token.encode() for data in files.values()) == 1
    assert all(path.startswith("/home/sprite/spare/releases/") for path in files)
    assert gate.rows["public health"][0] == "PASS"
    assert any(c[1].endswith("/services/http/restart") for c in calls)


def test_profile_reuse_and_limits(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARE_EXEC_MODE", "local")
    calls = []

    def fake(params, root, mode, checkpoint, emit):
        calls.append(params)
        root.mkdir()
        return {"status": "PASS", "execution_mode": mode, "winner": "minimal"}

    monkeypatch.setattr(orch, "run", fake)
    app = create_app(
        tmp_path, Box(httpx.MockTransport(lambda req: httpx.Response(403)))
    )
    with TestClient(app) as c:
        first = stream(c, KNOB)[-1]
        assert first["box"]["http_status"] == 403 and not first["box"]["saved"]
        assert (
            c.post(
                "/api/feedback",
                json={"project_id": first["id"], "error_mm": 0.3, "first_pass": False},
            ).status_code
            == 200
        )
        stream(c, KNOB)
        stream(c, {**KNOB, "tolerance_mm": 0.1})
        assert [p["tolerance_mm"] for p in calls] == [0.25, 0.4, 0.1]
        assert (
            c.post(
                "/api/design/stream",
                json={"family": "adjustment_knob", "parameters": KNOB},
            ).status_code
            == 429
        )


def test_cached_install(monkeypatch):
    calls = []

    def execute(name, script, timeout):
        calls.append(script)
        return "/usr/bin/openscad\ncached\n" if script == api.CACHE else "HTTP 200"

    monkeypatch.setattr(api, "execute", execute)
    gate = api.Gate()
    gate.install()
    assert calls == [api.CACHE, api.SETUP + api.CONTROL]
    assert gate.rows["dpkg recovery"] == ("PASS", None, "cached on persistent disk")


@pytest.mark.parametrize("status", [0, 1, 2])
def test_recovery_exit(monkeypatch, status):
    def request(method, path, body, timeout):
        assert body["argv"][:2] == ["bash", "-c"]
        proc = subprocess.run(body["argv"], text=True, capture_output=True, check=False)
        return {
            "type": "exec",
            "exit_status": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }

    monkeypatch.setattr(api, "request", request)
    script = (
        api.SETUP
        + f"pgrep() {{ return 1; }}\nroot() {{ return {status}; }}\n"
        + api.RECOVER
    )
    if not status:
        assert api.execute("test", script) == "dpkg ready\n"
    else:
        with pytest.raises(RuntimeError, match=f"exec exit {status}"):
            api.execute("test", script)


def test_success_text_cannot_mask_failure(monkeypatch):
    result = {
        "type": "exec",
        "exit_status": 1,
        "stdout": "dpkg ready" + "a" * 3000,
        "stderr": "reason" + "b" * 3000,
    }
    monkeypatch.setattr(api, "request", lambda *args: result)
    with pytest.raises(RuntimeError) as err:
        api.execute("test", "true")
    assert result["stdout"] in str(err.value) and result["stderr"] in str(err.value)
