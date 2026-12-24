#!/usr/bin/env python3
"""A small job API over the gflow CLI (Google Flow images and videos).

    POST /v1/jobs                     create a job, or return the one with this key
    GET  /v1/jobs/{key}               its state
    GET  /v1/jobs/{key}/files/{name}  a finished file
    GET  /health                      queue and hold state

A key is never submitted to Flow twice once the first submit may have been
charged. Jobs run one at a time with a pause between submits, because Flow
refuses bursts; after a refusal nothing is submitted until the hold ends.
"""
from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

KEY = re.compile(r"[A-Za-z0-9_-]{8,100}\Z")
IMAGE_TYPES = {".jpg", ".jpeg", ".png", ".webp"}
ROLES = {"image": {"reference"}, "video": {"start", "end", "reference"}}
MAX_BODY = 32 * 1024 * 1024
MAX_PROMPT = 8000
REFUSED = 10  # gflow exit code: Flow answered "unusual activity"


class BadRequest(ValueError):
    pass


def _choice(data, name, allowed):
    value = data.get(name)
    if value in (None, ""):
        return None
    value = str(value)
    if value not in allowed:
        raise BadRequest(f"{name} must be one of {', '.join(sorted(allowed))}")
    return value


def parse_request(data) -> tuple[dict, list[tuple[str, str, bytes]]]:
    """Validate a job request. Returns its parameters and (role, suffix, bytes) images."""
    if not isinstance(data, dict):
        raise BadRequest("the body must be a JSON object")
    unknown = set(data) - {"key", "kind", "prompt", "model", "aspect", "duration", "resolution", "count", "images"}
    if unknown:
        raise BadRequest(f"unknown fields: {', '.join(sorted(unknown))}")
    kind = _choice(data, "kind", {"image", "video"})
    prompt = str(data.get("prompt") or "").strip()
    if not kind or not prompt or len(prompt) > MAX_PROMPT:
        raise BadRequest(f"kind and a prompt of up to {MAX_PROMPT} characters are required")
    video = kind == "video"
    params = {
        "kind": kind,
        "prompt": prompt,
        "model": _choice(data, "model", {"omni-1.2-flash", "veo-lite"} if video else {"nano2", "nano2-lite", "nano3"}),
        "aspect": _choice(data, "aspect", {"9:16", "16:9"} if video else {"9:16", "16:9", "1:1", "4:3", "3:4"}),
        "resolution": _choice(data, "resolution", {"360p", "720p"} if video else {"1k", "2k"}),
        "duration": _choice(data, "duration", {str(n) for n in range(3, 16)}) if video else None,
        "count": int(_choice(data, "count", {"1", "2", "3", "4"}) or 1),
    }
    images = []
    for item in data.get("images") or []:
        role, name = str(item.get("role") or "reference"), str(item.get("name") or "image.jpg")
        suffix = Path(name).suffix.lower()
        if role not in ROLES[kind] or suffix not in IMAGE_TYPES:
            raise BadRequest(f"image {name!r}: role {role!r} or file type is not supported for {kind}")
        try:
            raw = base64.b64decode(str(item.get("data") or ""), validate=True)
        except ValueError as exc:
            raise BadRequest(f"image {name!r}: data is not base64") from exc
        if not raw:
            raise BadRequest(f"image {name!r} is empty")
        images.append((role, suffix, raw))
    roles = [role for role, _, _ in images]
    if roles.count("start") > 1 or roles.count("end") > 1 or ("end" in roles and "start" not in roles):
        raise BadRequest("a video takes one start image and optionally one end image")
    if "reference" in roles and "start" in roles:
        raise BadRequest("a video takes either start/end images or references, not both")
    return params, images


def command(gflow: str, params: dict, images: list[tuple[str, str]], out: str) -> list[str]:
    """The gflow command line for a job; ``images`` are (role, path)."""
    by_role = lambda role: [path for r, path in images if r == role]
    if params["kind"] == "image":
        args = [gflow, "image", "i2i" if images else "t2i", "--out", out]
    else:
        mode = "i2v" if by_role("start") else "r2v" if images else "t2v"
        args = [gflow, "video", mode, "--out-dir", out]
        for path in by_role("start"):
            args += ["--initial-frame", path]
        for path in by_role("end"):
            args += ["--end-frame", path]
    for path in by_role("reference"):
        args += ["--ref", path]
    for name in ("model", "aspect", "duration", "resolution"):
        if params.get(name):
            args += [f"--{name}", params[name]]
    if params["count"] > 1:
        args += ["--count", str(params["count"])]
    return [*args, "--json", "--", params["prompt"]]


def outcome(kind: str, code: int, stdout: str, files: list[str]) -> dict:
    """Turn a finished gflow run into a job state."""
    if code == 0 and files:
        return {"state": "done", "files": files}
    try:
        report = json.loads(stdout[stdout.index("{"):])
    except ValueError:
        report = {}
    error = report.get("error") if isinstance(report.get("error"), dict) else report
    charged = str(error.get("charged") or report.get("charged") or "").lower()
    if not charged:
        charged = "no" if kind == "image" or code == REFUSED else "maybe"
    text = str(error.get("detail") or error.get("message") or error.get("title") or "").strip()
    return {
        "state": "failed" if charged == "no" else "unknown",
        "error": text[:600] or f"gflow exited with code {code} and no file",
        "exit_code": code, "charged": charged, "files": files,
    }


class Jobs:
    def __init__(self, root: Path, gflow: str, *, gap=90.0, hold=3.5 * 3600, keep=2 * 86400, timeout=1500):
        self.root, self.gflow = Path(root), gflow
        self.gap, self.hold, self.keep, self.timeout = gap, hold, keep, timeout
        self.lock, self.wake = threading.RLock(), threading.Event()
        self.root.mkdir(parents=True, exist_ok=True)
        for job in self._all():  # a run cut off by a restart may have been submitted
            if job["state"] == "running":
                self._save({**job, "state": "failed" if job["params"]["kind"] == "image" else "unknown",
                            "error": "the server restarted during this job",
                            "charged": "no" if job["params"]["kind"] == "image" else "maybe"})

    # storage -------------------------------------------------------------
    def _path(self, key):
        return self.root / key / "job.json"

    def _save(self, job):
        path = self._path(job["key"])
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(job, ensure_ascii=False))
        os.replace(tmp, path)
        return job

    def get(self, key):
        try:
            return json.loads(self._path(key).read_text())
        except (OSError, ValueError):
            return None

    def _all(self):
        return [job for path in self.root.glob("*/job.json") if (job := self.get(path.parent.name))]

    def _meta(self, **update):
        path = self.root / "state.json"
        with self.lock:
            try:
                value = json.loads(path.read_text())
            except (OSError, ValueError):
                value = {}
            if update:
                value.update(update)
                path.write_text(json.dumps(value))
            return value

    # API -------------------------------------------------------------------
    def create(self, data):
        params, images = parse_request(data)
        key = str(data.get("key") or uuid.uuid4().hex)
        if not KEY.match(key):
            raise BadRequest("key must be 8-100 letters, digits, _ or -")
        digest = hashlib.sha256(json.dumps(params, sort_keys=True).encode())
        for role, _, raw in images:
            digest.update(role.encode() + hashlib.sha256(raw).digest())
        with self.lock:
            job = self.get(key)
            if job and job["digest"] != digest.hexdigest():
                raise BadRequest("this key belongs to a different request")
            if job and job["state"] != "failed":
                return job
            folder = self.root / key  # new, or failed without a charge: run it (again)
            shutil.rmtree(folder, ignore_errors=True)
            (folder / "in").mkdir(parents=True)
            stored = []
            for index, (role, suffix, raw) in enumerate(images, 1):
                path = folder / "in" / f"{index}{suffix}"
                path.write_bytes(raw)
                stored.append([role, str(path)])
            job = self._save({"key": key, "state": "queued", "created": time.time(), "digest": digest.hexdigest(),
                              "params": params, "images": stored, "files": []})
        self.wake.set()
        return job

    def file(self, key, name):
        job = self.get(key)
        path = self.root / key / "out" / name
        return path if job and name in job["files"] and path.is_file() else None

    def health(self):
        states = [job["state"] for job in self._all()]
        return {"ok": True, "queued": states.count("queued"), "running": states.count("running"),
                "hold_seconds": max(0, int(self._meta().get("hold_until", 0) - time.time()))}

    # worker ------------------------------------------------------------------
    def run_next(self) -> bool:
        """Run the oldest queued job if Flow may be asked now."""
        meta, now = self._meta(), time.time()
        if now < max(meta.get("hold_until", 0), meta.get("last_run", 0) + self.gap):
            return False
        with self.lock:
            queued = sorted((j for j in self._all() if j["state"] == "queued"), key=lambda j: j["created"])
            if not queued:
                return False
            job = self._save({**queued[0], "state": "running", "started": now})
        out = self.root / job["key"] / "out"
        out.mkdir(exist_ok=True)
        args = command(self.gflow, job["params"], job["images"], str(out))
        try:
            done = subprocess.run(args, capture_output=True, text=True, timeout=self.timeout, cwd=out)
            code, stdout, stderr = done.returncode, done.stdout, done.stderr
        except subprocess.TimeoutExpired as exc:
            code, stdout, stderr = -1, "", f"timeout: {exc}"
        files = sorted(p.name for p in out.iterdir()
                       if p.suffix.lower() in IMAGE_TYPES | {".mp4"} and p.stat().st_size)
        result = outcome(job["params"]["kind"], code, stdout, files)
        (self.root / job["key"] / "gflow.log").write_text(f"exit {code}\n{stdout}\n{stderr}"[-20000:])
        shutil.rmtree(self.root / job["key"] / "in", ignore_errors=True)  # do not keep people's photos
        self._save({**job, **result, "finished": time.time()})
        self._meta(last_run=time.time(), **({"hold_until": time.time() + self.hold} if code == REFUSED else {}))
        return True

    def clean(self):
        for job in self._all():
            if job["state"] not in ("queued", "running") and time.time() - job.get("finished", job["created"]) > self.keep:
                if job["state"] == "failed":
                    shutil.rmtree(self.root / job["key"], ignore_errors=True)
                else:  # keep the record: the key must stay spent
                    shutil.rmtree(self.root / job["key"] / "out", ignore_errors=True)

    def work(self):
        while True:
            try:
                self.clean()
                while self.run_next():
                    pass
            except Exception as exc:  # keep serving; the job stays as it was recorded
                print(f"worker error: {type(exc).__name__}: {exc}", flush=True)
            self.wake.wait(5)
            self.wake.clear()


def public(job: dict) -> dict:
    return {name: job[name] for name in ("key", "state", "files", "error", "exit_code", "charged") if name in job}


def handler(jobs: Jobs):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _json(self, status, value):
            body = json.dumps(value, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parts = self.path.split("?")[0].strip("/").split("/")
            if parts == ["health"]:
                return self._json(200, jobs.health())
            if parts[:2] == ["v1", "jobs"] and len(parts) in (3, 5) and KEY.match(parts[2]):
                if len(parts) == 3 and (job := jobs.get(parts[2])):
                    return self._json(200, public(job))
                if len(parts) == 5 and parts[3] == "files" and (path := jobs.file(parts[2], parts[4])):
                    self.send_response(200)
                    self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
                    self.send_header("Content-Length", str(path.stat().st_size))
                    self.end_headers()
                    with path.open("rb") as source:
                        shutil.copyfileobj(source, self.wfile)
                    return None
            return self._json(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self.close_connection = True
                return self._json(413, {"error": "the request is larger than 32 MB"})
            body = self.rfile.read(length)
            if self.path.rstrip("/") != "/v1/jobs":
                return self._json(404, {"error": "not found"})
            try:
                return self._json(202, public(jobs.create(json.loads(body or b"{}"))))
            except (BadRequest, ValueError, AttributeError) as exc:
                return self._json(400, {"error": str(exc)})

        def log_message(self, form, *args):
            print(f"{self.command} {self.path.split('?')[0]} {args[1] if len(args) > 1 else ''}", flush=True)

    return Handler


def main():
    home = Path.home()
    jobs = Jobs(Path(os.getenv("GFLOW_API_ROOT") or home / "api"), os.getenv("GFLOW_BIN") or str(home / ".local/bin/gflow"),
                gap=float(os.getenv("GFLOW_API_GAP_SECONDS") or 90))
    threading.Thread(target=jobs.work, daemon=True).start()
    address = (os.getenv("GFLOW_API_HOST") or "127.0.0.1", int(os.getenv("GFLOW_API_PORT") or 8200))
    print(f"gflow API on http://{address[0]}:{address[1]}", flush=True)
    ThreadingHTTPServer(address, handler(jobs)).serve_forever()


if __name__ == "__main__":
    main()
