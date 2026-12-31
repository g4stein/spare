# SPARE

SPARE compares three printable CAD variants per design. The controller filters geometrically impossible candidates before spending compute. For each survivor it forks the frozen template, applies a monthly limit and host egress policy, checks outbound access, runs the worker and verifies artifact hashes. Lowest sliced PLA grams rounded to 0.01 g wins, then shortest estimated print time, then variant name. These measurements are slicer estimates. Check machine settings before printing.

## Deployment

1. Set the Actions secret `SPRITES_API_TOKEN` to an organization token for `dy-dx` with Sprite creation, spend-limit, policy, service and file permissions. The repository variable `FLY_ORG` overrides the expected organization.
2. Authorize Box in Fly and grant the connector to `spare-controller` only. Allow folder creation, metadata and content reads, uploads and new versions. Set the optional Actions variable `BOX_CONNECTION_ID` to select one account. Never put Box credentials in the repository or Sprite.
3. From the default branch, run **Actions → Deploy SPARE → Run workflow**. This creates billable resources and makes the controller public. The summary reports the checkpoint, three fork checks, cleanup, public URL, health and Box access. If Box is missing, the action reports NO-GO even if the URL is already live. A connected health check verifies reads. Check `box.saved` on a completed project to verify uploads.
4. Run a design and a revision using the same browser session. Check the three file versions in Box under SPARE-Parts. If Box fails, the controller retains local artifacts and returns the error. Granting access later does not backfill old projects.

The controller starts one Uvicorn process on port 8080. SQLite and winning artifacts live under `/home/sprite/spare/data`. The active release holds a mode-0600 organization token on the controller only. Restrict controller access, rotate the token on redeploy and remove retired releases after verifying the new one. Never fork the controller. Template checkpoints, old releases and local projects persist until removed.

Each Sprite has at most a $1 monthly cap. This is **not an organization-wide credit ceiling**. Public designs and revisions share one active slot, three workers, three attempts per IP per hour and six attempts per rolling day. `SPARE_DAILY_RUNS` accepts 1–20 on the controller. Review Fly usage and remove orphaned workers after a force-stop. Normal failures run cleanup automatically.

## Local development

Install Python 3.11+, OpenSCAD and PrusaSlicer or Slic3r. From the repository root run

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r controller/requirements.txt pytest ruff httpx2
pytest -q
SPARE_EXEC_MODE=local SPARE_DATA_DIR="$PWD/data" python -m controller.app
```

Local mode executes CAD on this machine. A workstation without a Sprites gateway reports Box unavailable. The default execution mode requires a real token and `SPARE_TEMPLATE_CHECKPOINT`. The API never switches to local automatically.

## API

Keep the anonymous `spare` cookie for projects and feedback. In production use HTTPS. Health is at `GET /api/health`. Example local request

```sh
curl -N -c cookies.txt -H 'Content-Type: application/json' \
  -d '{"family":"drawer_handle","printer":"PLA","parameters":{"hole_spacing_mm":117,"handle_height_mm":32,"bar_width_mm":12,"wall_thickness_mm":2,"screw_diameter_mm":4}}' \
  http://localhost:8080/api/design/stream
```

Each SSE data line contains JSON with a stage and execution mode. Read through complete or error. Other parameter examples

| Family | Parameters |
|---|---|
| adjustment_knob | `{"shaft_diameter_mm":6,"d_flat_depth_mm":1,"outer_diameter_mm":26,"knob_height_mm":15,"knurl_count":16}` |
| cable_clip | `{"cable_diameter_mm":6,"slot_count":3,"desk_thickness_mm":20,"wall_thickness_mm":2}` |

- `GET /api/projects` lists the latest 50 session projects. Use `GET /api/projects/{id}` and `GET /api/projects/{id}/artifact/{kind}` for stl, scad, report or gcode.
- `POST /api/projects/{id}/revise` accepts `{"instruction":"Make this part 20mm wider"}` or `{"field":"bar_width_mm","delta_mm":2}`. Default width means handle spacing, knob outer diameter or clip cable diameter. Revisions keep the original printer tolerance.
- `POST /api/feedback` accepts `{"project_id":"<id>","error_mm":0.3,"first_pass":false}` once per project. Positive error means tight. A 0.3 mm diameter shortfall adds 0.15 mm radial allowance. New designs inherit the named printer's tolerance unless explicitly overridden with `tolerance_mm`. History reflects reported measurements only.
