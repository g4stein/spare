"""Run with python -m scripts.deploy_spare from a trusted checkout."""

import json
import os
import re
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from scripts import toolchain_gate as api

ROOT = Path(__file__).resolve().parents[1]
NAME = "spare-controller"
HOME = "/home/sprite/spare"


def write_file(path, data):
    """Write only to the controller. Do not put credentials into argv or service metadata."""
    query = urlencode({"path": path, "mode": "0600", "mkdirParents": "true"})
    req = Request(
        f"{api.API}/{NAME}/fs/write?{query}",
        method="PUT",
        data=data,
        headers={
            "Authorization": "Bearer " + os.environ["SPRITES_API_TOKEN"],
            "Sprites-Api-Version": "2026-12-01",
            "Content-Type": "application/octet-stream",
        },
    )
    with urlopen(req, timeout=90) as response:
        result = json.load(response)
    if result["size"] != len(data) or result["mode"].lstrip("0") != "600":
        raise RuntimeError("Controller file write was incomplete or not private")


def service(checkpoint, release):
    env = {
        "SPARE_TEMPLATE_CHECKPOINT": checkpoint,
        "SPRITE_NAME": NAME,
        "SPARE_EXEC_MODE": "sprites",
        "FLY_ORG": api.ORG,
    }
    if os.getenv("BOX_CONNECTION_ID"):
        env["BOX_CONNECTION_ID"] = os.environ["BOX_CONNECTION_ID"]
    return {
        "endpoint": {"port": 8080, "protocol": "http"},
        "desired_state": "running",
        "restart": "always",
        "description": "SPARE public CAD controller",
        "process": {
            "cwd": release,
            "argv": [
                "bash",
                "-c",
                'set -eu; SPRITES_API_TOKEN="$(cat .controller-token)"; export SPRITES_API_TOKEN; : "${SPRITES_API_TOKEN:?missing controller token}"; exec .venv/bin/python -m controller.app',
            ],
            "env": env,
        },
    }


def verify_health(url, checkpoint):
    if not re.fullmatch(r"https://[a-z0-9-]+\.sprites\.app", url):
        raise RuntimeError("Unexpected Sprite URL")
    for _ in range(12):
        try:
            with urlopen(url + "/api/health", timeout=15) as response:
                data = json.load(response)
            if (
                data["execution_mode"] == "sprites"
                and data["sprite"] == NAME
                and data["template_checkpoint"] == checkpoint
            ):
                return data
        except (URLError, TimeoutError, KeyError, ValueError) as exc:
            print(f"Health check retry: {exc}", flush=True)
        time.sleep(3)
    raise RuntimeError("Public health did not confirm the new checkpoint")


def deploy(gate):
    release = f"{HOME}/releases/{gate.run_id}"
    with gate.step("controller") as notes:
        try:
            info = api.request("GET", "/" + NAME)
        except api.APIError as exc:
            if exc.status != 404:
                raise
            api.request("POST", body={"name": NAME, "start": False})
            info = api.request("GET", "/" + NAME)
        if info.get("backend") != "sprites_2":
            raise RuntimeError("Controller requires Sprites 2")
        notes.append(api.limit(NAME, info))
    with gate.step("controller source"):
        api.execute(
            NAME, f"mkdir -p {release} {HOME}/data && chmod 700 {release} {HOME}/data"
        )
        sources = [
            *sorted((ROOT / "controller").glob("*.py")),
            ROOT / "controller/requirements.txt",
            api.WORKER,
            ROOT / "scripts/toolchain_gate.py",
        ]
        for path in sources:
            write_file(f"{release}/{path.relative_to(ROOT)}", path.read_bytes())
    with gate.step("controller dependencies"):
        api.execute(
            NAME,
            api.SETUP
            + f"""
cd {release}
if ! /usr/bin/python3 -m venv .venv; then
    apt_run update
    install_pkg python3-venv
    /usr/bin/python3 -m venv .venv
fi
.venv/bin/python -m pip install -q --retries 1 --timeout 25 -r controller/requirements.txt
.venv/bin/python -c 'import controller.app, uvicorn'
""",
            210,
        )
    with gate.step("HTTP service") as notes:
        write_file(
            release + "/.controller-token", os.environ["SPRITES_API_TOKEN"].encode()
        )
        path = f"/{NAME}/services/http"
        api.request("PUT", path, service(gate.run_id, release))
        api.request("POST", path + "/restart")
        api.request("PUT", "/" + NAME, {"url_settings": {"auth": "public"}})
        live = api.request("GET", "/" + NAME)
        if live["url_settings"]["auth"] != "public":
            raise RuntimeError("Public URL disabled")
        url = live["url"].rstrip("/")
        notes.append(url)
    with gate.step("public health") as notes:
        health = verify_health(url, gate.run_id)
        notes.append(f"[Live SPARE]({url}) · {gate.run_id}")
    with gate.step("Box gateway") as notes:
        status = health["box"]
        notes.append(str(status))
        if status["status"] != "connected":
            raise RuntimeError("Grant the Box connector to spare-controller in dy-dx")


def main():
    api.VARIANTS = ("minimal", "reinforced", "low_support")
    gate = api.Gate()
    for key in (
        "controller",
        "controller source",
        "controller dependencies",
        "HTTP service",
        "public health",
        "Box gateway",
    ):
        gate.plan(key)
    ok = False
    try:
        gate.run()
        deploy(gate)
        ok = True
    finally:
        gate.summary(ok)


if __name__ == "__main__":
    main()
