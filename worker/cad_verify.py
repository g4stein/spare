"""Read one handle specification from stdin. Write artifacts in --out."""

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter_ns

import numpy as np
import trimesh

VARIANTS = ("minimal", "reinforced", "low_support")
FIELDS = (
    "hole_spacing_mm",
    "handle_height_mm",
    "bar_width_mm",
    "wall_thickness_mm",
    "screw_diameter_mm",
    "tolerance_mm",
)
STEPS = ("input", "validation", "scad", "openscad", "trimesh", "slicer", "gcode")


@contextmanager
def timed(report, name):
    start = perf_counter_ns()
    try:
        yield
    except Exception:
        report["failed_step"] = name
        raise
    finally:
        report["timings_ms"][name] = (perf_counter_ns() - start) / 1e6


def dimensions(data):
    if not isinstance(data, dict):
        raise TypeError("Expected a JSON object")
    p = {"tolerance_mm": 0.25, **data}
    if set(p) != {*FIELDS, "variant"} or p["variant"] not in VARIANTS:
        raise ValueError(f"Expected {FIELDS} and variant in {VARIANTS}")
    for key in FIELDS:
        v = p[key]
        if type(v) not in (int, float) or not math.isfinite(v) or abs(v) > 10000:
            raise ValueError(f"Invalid millimetre value for {key}")
    return p


def bar_depth(p):
    return max(
        2 * p["wall_thickness_mm"],
        p["bar_width_mm"] * (0.75 if p["variant"] == "reinforced" else 0.5),
    )


def feasibility(p):
    """Smallest upward corrections on a 0.001 mm grid, keeping screw and wall choices."""
    q = p.copy()
    fixes, zones, reasons = {}, [], []

    def require(key, minimum, zone, why):
        if q[key] < minimum - 1e-9:
            q[key] = fixes[key] = math.ceil(minimum * 1000 - 1e-8) / 1000
            zones.append(zone)
            reasons.append(why)

    require("screw_diameter_mm", 0.1, "screw", "nonphysical screw diameter")
    require("tolerance_mm", 0, "bore", "negative radial tolerance")
    require("wall_thickness_mm", 1.6, "wall", "thin wall")
    d = q["screw_diameter_mm"]
    # Circumscribe a 96-sided hole around the requested clearance circle.
    bore = (d + 2 * q["tolerance_mm"]) / math.cos(math.pi / 96)
    require(
        "bar_width_mm",
        max(d + 4, bore + 2 * q["wall_thickness_mm"]),
        "boss walls",
        "insufficient material around bore",
    )
    require(
        "hole_spacing_mm",
        max(25, q["bar_width_mm"] + 0.001),
        "mounts",
        "spacing below 25 mm or intersecting bosses",
    )
    require(
        "handle_height_mm",
        bar_depth(q) + max(d, 1.6),
        "grip",
        "insufficient post depth",
    )
    return {
        "rejection_reason": ", ".join(reasons) or None,
        "interference_zones": zones,
        "suggested_fix": fixes,
    }


def scad(p):
    spacing, h, w, _, d, t = (p[k] for k in FIELDS)
    # Invert the low-support variant onto its flat grip. Holes open upwards.
    transform = (
        f"translate([0,0,{h}]) rotate([180,0,0])"
        if p["variant"] == "low_support"
        else ""
    )
    return f"""// SPARE {p["variant"]} | mm
$fn = 96;
pitch = {spacing};
height = {h};
width = {w};
grip = {bar_depth(p)};
radius = ({d}/2 + {t}) / cos(180/$fn);
{transform}
difference() {{
  union() {{
    translate([-(pitch+width)/2,-width/2,height-grip])
      cube([pitch+width,width,grip]);
    for (x = [-pitch/2,pitch/2])
      translate([x,0,0]) cylinder(h=height-grip+0.1, d=width);
  }}
  for (x = [-pitch/2,pitch/2])
    translate([x,0,-0.1]) cylinder(h=height-grip+0.1, r=radius);
}}
"""


def compile_stl(folder, report):
    for backend, args in [("manifold", ["--backend=manifold"]), ("default", [])]:
        report["backend"] = backend
        with timed(report, "openscad_" + backend):
            proc = subprocess.run(
                ["openscad", *args, "-o", "handle.stl", "handle.scad"],
                check=False,
                cwd=folder,
                capture_output=True,
                text=True,
                timeout=120,
            )
        if not proc.returncode and (folder / "handle.stl").is_file():
            return
        log = proc.stderr + proc.stdout
        if args and re.search(
            r"(?im)^(?=.*backend)(?=.*(?:unrecogni[sz]ed|unknown|unsupported|not supported|invalid)).*$",
            log,
        ):
            continue
        raise RuntimeError(log[-1500:] or "OpenSCAD produced no STL")


def clearance(mesh, p):
    """Measure the nearest cut edge at each screw axis without spatial-index extras."""
    depth = p["handle_height_mm"] - bar_depth(p)
    target = p["screw_diameter_mm"] / 2 + p["tolerance_mm"]
    measured = []
    for fraction in (0.001, 0.5, 0.999):
        z = depth * fraction
        if p["variant"] == "low_support":
            z = p["handle_height_mm"] - z
        edges = trimesh.intersections.mesh_plane(mesh, [0, 0, 1], [0, 0, z])[:, :, :2]
        if not len(edges):
            return False, []
        delta = edges[:, 1] - edges[:, 0]
        for sign in (-1, 1):
            start = edges[:, 0] - [sign * p["hole_spacing_mm"] / 2, 0]
            u = -(start * delta).sum(1) / np.maximum((delta**2).sum(1), 1e-20)
            nearest = start + delta * u.clip(0, 1)[:, None]
            measured.append(float(np.linalg.norm(nearest, axis=1).min()))
    return all(abs(r - target) < 0.001 for r in measured), measured


def inspect_stl(path, p):
    mesh = trimesh.load_mesh(path)
    w = p["bar_width_mm"]
    expected = [p["hole_spacing_mm"] + w, w, p["handle_height_mm"]]
    volume = float(mesh.volume) / 1000
    clear, radii = clearance(mesh, p)
    return {
        "watertight": bool(mesh.is_watertight),
        "solid": bool(mesh.is_volume),
        "bounding_box_mm": mesh.extents.tolist(),
        "expected_mm": expected,
        "bounds_ok": bool(np.allclose(mesh.extents, expected, atol=0.01, rtol=0)),
        "volume_cm3": volume,
        "pla_mass_g": volume * 1.24,
        "mounting_clearance": clear,
        "bore_radii_mm": radii,
    }


def slice_stl(folder, p, report):
    for tool in ("prusa-slicer", "slic3r"):
        if not shutil.which(tool):
            continue
        report["slicer"] = tool
        args = ["--export-gcode"] if tool == "prusa-slicer" else []
        if p["variant"] != "low_support":
            args.append("--support-material")
        proc = subprocess.run(
            [
                tool,
                *args,
                "--filament-diameter",
                "1.75",
                "--layer-height",
                "0.2",
                "--output",
                "handle.gcode",
                "handle.stl",
            ],
            check=False,
            cwd=folder,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if not proc.returncode and (folder / "handle.gcode").is_file():
            return
        report.setdefault("slicer_errors", {})[tool] = (proc.stderr + proc.stdout)[
            -1200:
        ]
        (folder / "handle.gcode").unlink(missing_ok=True)
    raise RuntimeError(
        str(report.get("slicer_errors", "Install prusa-slicer or slic3r"))
    )


def parse_gcode(path):
    pos = [0.0, 0.0, 0.0, 0.0]
    relative = extruder_relative = False
    feed = seconds = filament = 0.0
    layers = set()
    segments = []
    estimate = None
    used = None
    with path.open() as lines:
        for line in lines:
            code, _, comment = line.partition(";")
            if "estimated printing time" in comment and "silent" not in comment:
                estimate = sum(
                    float(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
                    for n, unit in re.findall(r"([\d.]+)\s*([dhms])", comment)
                )
            match = re.search(
                r"filament used(?: \[mm\])?\s*=\s*([\d.]+)(?:mm|\s|$)",
                comment,
                re.IGNORECASE,
            )
            if match:
                used = float(match[1])
            words = code.split()
            if not words:
                continue
            op = words[0]
            if op in ("M82", "M83"):
                extruder_relative = op == "M83"
            if op in ("G90", "G91"):
                relative = extruder_relative = op == "G91"
            if op not in ("G0", "G1", "G92"):
                continue
            values = {s[0]: float(s[1:]) for s in words[1:] if s[0] in "XYZEF"}
            old = pos.copy()
            for i, key in enumerate("XYZE"):
                if key in values:
                    rel = extruder_relative if i == 3 else relative
                    pos[i] = values[key] + (old[i] if rel and op != "G92" else 0)
            if op == "G92":
                continue
            feed = values.get("F", feed)
            distance = math.dist(pos[:3], old[:3])
            extrusion = pos[3] - old[3]
            if feed > 0:
                seconds += (distance or abs(extrusion)) * 60 / feed
            if extrusion > 0 and distance > 0:
                filament += extrusion
                layers.add(pos[2])
                segments.append([old[:3], pos[:3]])
    if not segments or not (estimate or seconds):
        raise ValueError("No printable toolpath or time estimate")
    indices = np.linspace(0, len(segments) - 1, min(400, len(segments)), dtype=int)
    return {
        "layer_count": len(layers),
        "filament_mm": used or filament,
        "estimated_time_s": estimate or round(seconds, 3),
        "time_source": "slicer" if estimate else "feedrate",
        "preview_segments": [segments[i] for i in indices],
    }


def verify(raw, folder):
    folder.mkdir(parents=True, exist_ok=True)
    start = perf_counter_ns()
    r = {
        "status": "ERROR",
        "backend": None,
        "slicer": None,
        "metrics": {},
        "timings_ms": dict.fromkeys(STEPS),
        "rejection_reason": None,
        "interference_zones": [],
        "suggested_fix": {},
    }
    try:
        with timed(r, "input"):
            for suffix in ("scad", "stl", "gcode"):
                (folder / ("handle." + suffix)).unlink(missing_ok=True)
            p = dimensions(json.loads(raw))
            r["parameters"] = p
        with timed(r, "validation"):
            r.update(feasibility(p))
        if r["rejection_reason"]:
            r["status"] = "REJECTED"
        else:
            with timed(r, "scad"):
                (folder / "handle.scad").write_text(scad(p))
            with timed(r, "openscad"):
                compile_stl(folder, r)
            with timed(r, "trimesh"):
                r["metrics"] = inspect_stl(folder / "handle.stl", p)
                for key in ("watertight", "solid", "bounds_ok", "mounting_clearance"):
                    if not r["metrics"][key]:
                        raise ValueError(f"Mesh failed {key}")
            with timed(r, "slicer"):
                slice_stl(folder, p, r)
            with timed(r, "gcode"):
                r["metrics"].update(parse_gcode(folder / "handle.gcode"))
            r["status"] = "PASS"
    except Exception as exc:  # noqa: BLE001 - serialize all tool failures at the CLI boundary
        r["error"] = f"{type(exc).__name__}: {exc}"
    r["timings_ms"]["total"] = (perf_counter_ns() - start) / 1e6
    (folder / "verification_report.json").write_text(
        json.dumps(r, allow_nan=False) + "\n"
    )
    return r


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("."))
    args = parser.parse_args()
    result = verify(sys.stdin.read(), args.out)
    print(json.dumps(result))
    sys.exit(int(result["status"] == "ERROR"))
