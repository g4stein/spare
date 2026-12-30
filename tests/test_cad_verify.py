import io
import json
import shutil
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import toolchain_gate as gate
from worker import cad_verify as cad

BASE = {
    "hole_spacing_mm": 117,
    "handle_height_mm": 32,
    "bar_width_mm": 12,
    "wall_thickness_mm": 2,
    "screw_diameter_mm": 4,
    "variant": "minimal",
}


@pytest.mark.parametrize(
    "variant,depth,inverted",
    [("minimal", 6, False), ("reinforced", 9, False), ("low_support", 6, True)],
)
def test_source(variant, depth, inverted):
    p = cad.dimensions(dict(BASE, variant=variant))
    source = cad.scad(p)
    assert p["tolerance_mm"] == 0.25
    assert f"grip = {depth}.0;" in source
    assert ("rotate([180,0,0])" in source) == inverted
    assert "difference()" in source and "pitch = 117;" in source


def check_report(folder, r):
    assert json.loads((folder / "verification_report.json").read_text()) == r
    assert r["status"] in ("PASS", "REJECTED", "ERROR")
    assert {
        "rejection_reason",
        "interference_zones",
        "suggested_fix",
        "metrics",
        "backend",
        "slicer",
        "timings_ms",
    } <= r.keys()
    assert set(cad.STEPS) <= r["timings_ms"].keys()
    assert all(t is None or t >= 0 for t in r["timings_ms"].values())


@pytest.mark.parametrize(
    "changes,key,minimum",
    [
        ({"hole_spacing_mm": 12}, "hole_spacing_mm", 25),
        ({"wall_thickness_mm": 1}, "wall_thickness_mm", 1.6),
        ({"bar_width_mm": 6, "wall_thickness_mm": 1.6}, "bar_width_mm", 8),
        ({"hole_spacing_mm": 30, "bar_width_mm": 32}, "hole_spacing_mm", 32.001),
        ({"handle_height_mm": 5}, "handle_height_mm", 10),
        ({"tolerance_mm": -1}, "tolerance_mm", 0),
    ],
)
def test_reject_before_render(tmp_path, monkeypatch, changes, key, minimum):
    monkeypatch.setattr(cad, "scad", lambda p: pytest.fail("render attempted"))
    p = dict(BASE, **changes)
    report = cad.verify(json.dumps(p), tmp_path)
    check_report(tmp_path, report)
    assert report["status"] == "REJECTED"
    assert report["rejection_reason"] and report["interference_zones"]
    assert report["timings_ms"]["openscad"] is None
    assert report["suggested_fix"][key] == minimum
    p.update(report["suggested_fix"])
    assert not cad.feasibility(cad.dimensions(p))["suggested_fix"]
    assert not (tmp_path / "handle.scad").exists()


@pytest.mark.parametrize(
    "raw",
    [
        "{",
        "[]",
        json.dumps(dict(BASE, bar_width_mm=True)),
        json.dumps(dict(BASE, variant="unknown")),
    ],
)
def test_error_schema(raw, tmp_path):
    report = cad.verify(raw, tmp_path)
    check_report(tmp_path, report)
    assert report["status"] == "ERROR" and report["error"]


def test_gcode(tmp_path):
    file = tmp_path / "test.gcode"
    file.write_text(
        "G90\nM83\nG1 Z0.2 F600\n"
        + "G1 X1 E0.1\nG1 X0 E0.1\n" * 300
        + "G92 E0\nG1 Z0.4\nG1 X4 E0.2\n; estimated printing time (normal mode) = 1h 2m 3s\n"
    )
    result = cad.parse_gcode(file)
    assert result["layer_count"] == 2 and result["estimated_time_s"] == 3723
    assert result["filament_mm"] == pytest.approx(60.2)
    assert len(result["preview_segments"]) == 400
    assert result["preview_segments"][-1][1] == [4, 0, 0.4]


@pytest.mark.parametrize("variant", cad.VARIANTS)
def test_real_toolchain(tmp_path, variant):
    if not shutil.which("openscad") or not any(
        map(shutil.which, ["prusa-slicer", "slic3r"])
    ):
        pytest.skip("Requires OpenSCAD and a slicer")
    report = cad.verify(json.dumps(dict(BASE, variant=variant)), tmp_path)
    check_report(tmp_path, report)
    assert report["status"] == "PASS", report.get("error")
    m = report["metrics"]
    assert m["bounding_box_mm"] == pytest.approx([129, 12, 32])
    assert m["watertight"] and m["mounting_clearance"] and m["solid"]
    assert m["pla_mass_g"] == pytest.approx(1.24 * m["volume_cm3"])
    assert m["layer_count"] > 0 and m["filament_mm"] > 0 and m["estimated_time_s"] > 0
    assert 0 < len(m["preview_segments"]) <= 400
    assert report["backend"] in ("default", "manifold")


def test_stream_failure():
    response = io.BytesIO(
        b'{"type":"info"}\n{"type":"error","error":{"message":"billing blocked"}}\n'
    )
    response.status = 200
    with pytest.raises(gate.APIError, match="HTTP 200.*billing blocked"):
        gate.decode(response, True)


@pytest.mark.parametrize("fail", [True, False])
def test_parallel_cleanup(monkeypatch, fail):
    job = gate.Gate()
    barrier = threading.Barrier(2, timeout=5)
    deleted = []

    def request(method, path="", body=None, timeout=120):
        if path.startswith("?"):
            return {"org": {"name": gate.ORG}}
        if method == "DELETE":
            deleted.append(path)
            return {}
        if path.endswith("/fork"):
            assert body["id"] == job.run_id and body["ephemeral_disk"]
            barrier.wait()
            return {"type": "fork", "sprite_name": body["new_sprite_name"]}
        if "/checkpoints/" in path:
            return {"id": job.run_id}
        if path.endswith("/policy/network"):
            if fail and "minimal" in path:
                raise gate.APIError(403, "policy refused")
            return gate.DENY
        if method == "PUT":
            return body
        return {"backend": "sprites_2"}

    def execute(name, script, *args, **kwargs):
        if "--out run" not in script:
            return ""
        reject = '"hole_spacing_mm": 12,' in script
        return json.dumps(
            {
                "status": "REJECTED" if reject else "PASS",
                "suggested_fix": {"hole_spacing_mm": 25} if reject else {},
                "backend": "default",
                "slicer": "prusa-slicer",
                "metrics": {"mounting_clearance": True},
                "timings_ms": dict.fromkeys(cad.STEPS, None if reject else 1),
            }
        )

    monkeypatch.setattr(gate, "request", request)
    monkeypatch.setattr(gate, "execute", execute)
    if fail:
        with pytest.raises(gate.APIError, match="403"):
            job.run()
    else:
        job.run()
    assert sorted(deleted) == [f"/spare-{v}-{job.run_id}" for v in gate.VARIANTS]


def test_backend_fallback(tmp_path, monkeypatch):
    calls = []

    def render(args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return cad.subprocess.CompletedProcess(
                args, 1, "", "unrecognised option '--backend=manifold'"
            )
        (tmp_path / "handle.stl").touch()
        return cad.subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(cad.subprocess, "run", render)
    report = {"timings_ms": {}}
    cad.compile_stl(tmp_path, report)
    assert report["backend"] == "default"
    assert "--backend=manifold" in calls[0] and "--backend=manifold" not in calls[1]


def test_http_denied(monkeypatch):
    def deny(req, timeout):
        assert req.get_header("Sprites-api-version") == "2026-12-01"
        raise gate.HTTPError(
            req.full_url,
            402,
            "Payment Required",
            {},
            io.BytesIO(b'{"message":"add payment method"}'),
        )

    monkeypatch.setenv("SPRITES_API_TOKEN", "dummy")
    monkeypatch.setattr(gate, "urlopen", deny)
    with pytest.raises(gate.APIError, match="HTTP 402.*add payment method"):
        gate.request("POST", body={"name": gate.TEMPLATE})
