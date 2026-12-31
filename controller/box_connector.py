"""Box via the in-VM Sprites connector only. Never follow off-gateway redirects."""

import json
import os
import re

import httpx

from controller.orchestrator import FILES

GATEWAY = "http://sprite.internal/v1/gateway/"
BUNDLE = ("scad", "stl", "report")


class Box:
    def __init__(self, transport=None):
        self.transport = transport

    def client(self):
        return httpx.Client(
            transport=self.transport,
            timeout=12,
            trust_env=False,
            follow_redirects=False,
        )

    @staticmethod
    def discover(client):
        entries = client.get(GATEWAY + "list").raise_for_status().json()["connections"]
        chosen = os.getenv("BOX_CONNECTION_ID")
        for entry in entries:
            base = (entry.get("gateway_base_url") or "").rstrip("/")
            if not base and entry.get("provider") == "box":
                base = (
                    GATEWAY
                    + "box/"
                    + str(entry.get("connection_id") or entry.get("id") or "")
                )
            if re.fullmatch(re.escape(GATEWAY) + r"box/[A-Za-z0-9_-]+", base) and (
                not chosen or base.endswith("/" + chosen)
            ):
                return base
        raise LookupError("Box connector unavailable")

    @staticmethod
    def error(exc):
        return {
            "status": "error",
            "http_status": exc.response.status_code
            if isinstance(exc, httpx.HTTPStatusError)
            else None,
            "reason": type(exc).__name__,
        }

    def status(self):
        try:
            with self.client() as client:
                base = self.discover(client)
                res = client.get(base + "/2.0/folders/0?fields=id").raise_for_status()
                if str(res.json()["id"]) != "0":
                    raise ValueError("Unexpected Box root")
                return {"status": "connected", "http_status": res.status_code}
        except (
            httpx.HTTPError,
            LookupError,
            StopIteration,
            ValueError,
            TypeError,
            OSError,
        ) as exc:
            return self.error(exc)

    @staticmethod
    def folder(client, base):
        url = base + "/2.0/folders"
        res = client.post(url, json={"name": "SPARE-Parts", "parent": {"id": "0"}})
        if res.status_code == 409:
            conflict = res.json()["context_info"]["conflicts"]
            items = conflict if isinstance(conflict, list) else [conflict]
            return next(
                i["id"]
                for i in items
                if i["type"] == "folder" and i["name"] == "SPARE-Parts"
            )
        return res.raise_for_status().json()["id"]

    def archive(self, project_id, root, previous=None):
        files = dict((previous or {}).get("files", {}))
        try:
            with self.client() as client:
                base = self.discover(client)
                folder = self.folder(client, base)
                for key in BUNDLE:
                    file = root / FILES[key]
                    prior = (previous or {}).get("files", {}).get(key)
                    attrs = {"name": project_id + "-" + file.name}
                    if prior:
                        path = f"/files/{prior['id']}/content"
                    else:
                        path = "/files/content"
                        attrs["parent"] = {"id": folder}
                    # Multipart attributes must precede file bytes for Box.
                    res = client.post(
                        base + "/api/2.0" + path,
                        files=[
                            (
                                "attributes",
                                (None, json.dumps(attrs), "application/json"),
                            ),
                            (
                                "file",
                                (
                                    attrs["name"],
                                    file.read_bytes(),
                                    "application/octet-stream",
                                ),
                            ),
                        ],
                        headers={"If-Match": prior["etag"]}
                        if prior and prior.get("etag")
                        else {},
                    )
                    item = res.raise_for_status().json()["entries"][0]
                    files[key] = {
                        "id": item["id"],
                        "version": item["file_version"]["id"],
                        "etag": item.get("etag"),
                    }
                return {
                    "status": "connected",
                    "http_status": res.status_code,
                    "saved": True,
                    "files": files,
                }
        except (
            httpx.HTTPError,
            LookupError,
            StopIteration,
            ValueError,
            TypeError,
            OSError,
        ) as exc:
            return {**self.error(exc), "saved": False, "files": files}

    def prior(self, archive):
        """Use Box revision metadata; binary content redirects must stay off the client."""
        with self.client() as client:
            base = self.discover(client)
            for key in ("scad", "report"):
                prior = archive["files"][key]
                item = (
                    client.get(
                        base + f"/2.0/files/{prior['id']}?fields=file_version,etag"
                    )
                    .raise_for_status()
                    .json()
                )
                if item["file_version"]["id"] != prior["version"]:
                    raise ValueError("Box version conflict")
            res = client.get(
                base + f"/2.0/files/{archive['files']['report']['id']}/content"
            )
            if res.is_redirect:
                return None
            return res.raise_for_status().json()["parameters"]
