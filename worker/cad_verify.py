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


FAMILY_FIELDS = {
    "drawer_handle": FIELDS,
    "adjustment_knob": (
        "shaft_diameter_mm",
        "d_flat_depth_mm",
        "outer_diameter_mm",
        "knob_height_mm",
        "knurl_count",
        "tolerance_mm",
    ),
    "cable_clip": (
        "cable_diameter_mm",
        "slot_count",
        "desk_thickness_mm",
        "wall_thickness_mm",
        "tolerance_mm",
    ),
}
MAXIMUM = dict(zip(FIELDS, (170, 70, 35, 6, 12, 1), strict=True)) | {
    "shaft_diameter_mm": 20,
    "d_flat_depth_mm": 10,
    "outer_diameter_mm": 75,
    "knob_height_mm": 50,
    "knurl_count": 48,
    "cable_diameter_mm": 16,
    "slot_count": 8,
    "desk_thickness_mm": 55,
}


def dimensions(data):
    if not isinstance(data, dict):
        raise TypeError("Expected a JSON object")
    p = {"family": "drawer_handle", "tolerance_mm": 0.25, **data}
    fields = FAMILY_FIELDS.get(p["family"], ())
    if (
        not fields
        or set(p) != {*fields, "family", "variant"}
        or p["variant"] not in VARIANTS
    ):
        raise ValueError(f"Expected {fields} and variant in {VARIANTS}")
    for key in fields:
        v = p[key]
        if type(v) not in (int, float) or not math.isfinite(v) or abs(v) > 10000:
            raise ValueError(f"Invalid number for {key}")
        if key.endswith("_count") and type(v) is not int:
            raise ValueError(f"{key} must be an integer")
    return p


def clip_dims(p):
    wall = p["wall_thickness_mm"] + (0.8 if p["variant"] == "reinforced" else 0)
    diameter = p["cable_diameter_mm"] + 2 * p["tolerance_mm"]
    gap = p["desk_thickness_mm"] + 2 * p["tolerance_mm"]
    pitch = diameter + wall
    width = wall + max(18, pitch * p["slot_count"])
    depth = {"minimal": 10, "reinforced": 15, "low_support": 12}[p["variant"]]
    return wall, diameter, gap, pitch, width, depth


def knob_scad(p):
    # Through D-bore, open along the print axis. Leave a continuous base ring.
    d = p["outer_diameter_mm"]
    h = p["knob_height_mm"]
    n = p["knurl_count"]
    radius = p["shaft_diameter_mm"] / 2 + p["tolerance_mm"]
    flat = radius - p["d_flat_depth_mm"]
    flute = {"minimal": 1.1, "reinforced": 0.65, "low_support": 0.85}[p["variant"]]
    ring = {"minimal": 0.8, "reinforced": 2, "low_support": 1.2}[p["variant"]]
    return f"""// SPARE D-shaft knob | {p["variant"]}
$fn=96;
difference() {{
  cylinder(d={d}, h={h});
  translate([0,0,-0.1]) linear_extrude({h + 0.2})
    intersection() {{
      circle(r={radius}/cos(180/$fn));
      translate([-50,-50]) square([{50 + flat},100]);
    }}
  for(i=[0:{n - 1}]) rotate([0,0,i*360/{n}])
    translate([{d / 2},0,{ring}]) cylinder(r={flute},h={h},$fn=20);
}}
"""


def clip_scad(p):
    wall, d, gap, pitch, width, depth = clip_dims(p)
    top = gap + 2 * wall + d
    throat = d * (0.88 if p["variant"] == "low_support" else 0.78)
    return f"""// SPARE edge clip | {p["variant"]} | print on side
$fn=96;
linear_extrude({depth}) difference() {{
  square([{width},{top}]);
  translate([{wall},{wall}]) square([{width + 1},{gap}]);
  for (i=[0:{p["slot_count"] - 1}])
    translate([{width}-({pitch}*(i+0.5)),{top - d / 2}]) {{
      circle(r={d / 2}/cos(180/$fn));
      translate([{-throat / 2},0]) square([{throat},{d}]);
    }}
}}
"""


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
            q[key] = fixes[key] = (
                math.ceil(minimum)
                if key.endswith("_count")
                else math.ceil(minimum * 1000 - 1e-8) / 1000
            )
            zones.append(zone)
            reasons.append(why)

    def maximum(key, upper, zone, why):
        if q[key] > upper:
            q[key] = fixes[key] = upper
            zones.append(zone)
            reasons.append(why)

    def result():
        return {
            "rejection_reason": ", ".join(reasons) or None,
            "interference_zones": zones,
            "suggested_fix": fixes,
        }

    for key in FAMILY_FIELDS[q["family"]]:
        maximum(key, MAXIMUM[key], key, f"{key} exceeds {MAXIMUM[key]}")
    require("tolerance_mm", 0, "fit", "negative radial tolerance")
    if q["family"] == "adjustment_knob":
        require("shaft_diameter_mm", 2, "shaft", "shaft below 2 mm")
        require("d_flat_depth_mm", 0.3, "D-flat", "flat too shallow")
        maximum(
            "d_flat_depth_mm",
            q["shaft_diameter_mm"] / 2,
            "D-flat",
            "flat crosses shaft center",
        )
        require("knob_height_mm", 6, "hub", "hub below 6 mm")
        require("knurl_count", 4, "grip", "fewer than four flutes")
        flute = {"minimal": 1.1, "reinforced": 0.65, "low_support": 0.85}[q["variant"]]
        bore = (q["shaft_diameter_mm"] + 2 * q["tolerance_mm"]) / math.cos(math.pi / 96)
        require(
            "outer_diameter_mm",
            bore + 2 * (flute + 1.6),
            "hub wall",
            "flutes intersect shaft wall",
        )
        require(
            "outer_diameter_mm",
            (2 * flute + 0.4) / math.sin(math.pi / q["knurl_count"]),
            "knurls",
            "adjacent flutes collide",
        )
        return result()
    require("wall_thickness_mm", 1.6, "wall", "thin wall")
    if q["family"] == "cable_clip":
        require("slot_count", 1, "slots", "at least one cable slot required")
        require("desk_thickness_mm", 3, "desk opening", "desk below 3 mm")
        require("cable_diameter_mm", 2, "channel", "cable below 2 mm")
        wall, _, _, pitch, _, _ = clip_dims(q)
        maximum(
            "slot_count",
            math.floor((195 - wall) / pitch),
            "build plate",
            "channels exceed 195 mm print envelope",
        )
        return result()
    require("screw_diameter_mm", 0.1, "screw", "nonphysical screw diameter")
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
    maximum(
        "hole_spacing_mm",
        195 - q["bar_width_mm"],
        "build plate",
        "handle exceeds 195 mm print envelope",
    )
    require(
        "handle_height_mm",
        bar_depth(q) + max(d, 1.6),
        "grip",
        "insufficient post depth",
    )
    return result()


def scad(p):
    if p["family"] == "adjustment_knob":
        return knob_scad(p)
    if p["family"] == "cable_clip":
        return clip_scad(p)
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


def profile_clearance(mesh, p):
    # Intersect a true STL cross-section with a transverse line through the fit.
    knob = p["family"] == "adjustment_knob"
    if knob:
        d = p["outer_diameter_mm"]
        expected = [d, d, p["knob_height_mm"]]
        r = p["shaft_diameter_mm"] / 2 + p["tolerance_mm"]
        checks = [(0, [-r, r - p["d_flat_depth_mm"]])]
    else:
        wall, d, gap, pitch, width, depth = clip_dims(p)
        expected = [width, gap + 2 * wall + d, depth]
        checks = [(wall + gap / 2, [wall])]
        for i in range(p["slot_count"]):
            x = width - pitch * (i + 0.5)
            checks.append((expected[1] - d / 2, [x - d / 2, x + d / 2]))
    lines = trimesh.intersections.mesh_plane(
        mesh, [0, 0, 1], [0, 0, expected[2] * 0.53]
    )
    a, b = lines[:, 0], lines[:, 1]
    for y, targets in checks:
        keep = (a[:, 1] > y) != (b[:, 1] > y)
        delta = b[keep] - a[keep]
        xs = a[keep, 0] + (y - a[keep, 1]) * delta[:, 0] / delta[:, 1]
        if any(not np.any(abs(xs - t) < 0.015) for t in targets):
            return expected, False
    return expected, True


def inspect_stl(path, p):
    mesh = trimesh.load_mesh(path)
    volume = float(mesh.volume) / 1000
    radii = []
    if p["family"] == "drawer_handle":
        w = p["bar_width_mm"]
        expected = [p["hole_spacing_mm"] + w, w, p["handle_height_mm"]]
        clear, radii = clearance(mesh, p)
    else:
        expected, clear = profile_clearance(mesh, p)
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
        if p["family"] == "drawer_handle" and p["variant"] != "low_support":
            args.append("--support-material")
        proc = subprocess.run(
            [
                "/usr/bin/prusa-slicer"
                if tool == "prusa-slicer" and Path("/usr/bin/prusa-slicer").is_file()
                else tool,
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
        "filament_g": (used or filament) * math.pi * 0.875**2 * 1.24 / 1000,
        "estimated_time_s": estimate or round(seconds, 3),
        "time_source": "slicer" if estimate else "feedrate",
        "preview_segments": [segments[i] for i in indices],
    }


def verify(raw, folder, progress=None):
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
            if progress:
                progress("openscad")
            with timed(r, "openscad"):
                compile_stl(folder, r)
            if progress:
                progress("trimesh")
            with timed(r, "trimesh"):
                r["metrics"] = inspect_stl(folder / "handle.stl", p)
                for key in ("watertight", "solid", "bounds_ok", "mounting_clearance"):
                    if not r["metrics"][key]:
                        raise ValueError(f"Mesh failed {key}")
            if progress:
                progress("slicer")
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
    parser.add_argument("--progress", action="store_true")
    args = parser.parse_args()
    result = verify(
        sys.stdin.read(),
        args.out,
        (lambda stage: print(stage, file=sys.stderr, flush=True))
        if args.progress
        else None,
    )
    print(json.dumps(result))
    sys.exit(int(result["status"] == "ERROR"))
