import base64
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import gflow_api as api

PNG = base64.b64encode(b"\x89PNG photo").decode()
FAKE = """#!/bin/sh
echo run >> "$0.calls"
[ -f "$0.exit" ] && { cat "$0.exit.json" 2>/dev/null; exit "$(cat "$0.exit")"; }
while [ $# -gt 0 ]; do case $1 in --out|--out-dir) out=$2;; esac; shift; done
printf result > "$out/clip.mp4"; echo '{"status":"ok"}'
"""


@pytest.fixture
def jobs(tmp_path):
    fake = tmp_path / "gflow"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    made = api.Jobs(tmp_path / "api", str(fake), gap=0)
    made.fake = fake
    made.calls = lambda: (tmp_path / "gflow.calls").read_text().count("run") if (tmp_path / "gflow.calls").exists() else 0
    return made


def video(**extra):
    return {"key": "order-0001", "kind": "video", "prompt": "she smiles",
            "images": [{"role": "start", "name": "a.png", "data": PNG}], **extra}


def test_a_job_runs_once_and_drops_the_input_photo(jobs):
    assert jobs.create(video())["state"] == "queued"
    assert jobs.run_next() and jobs.get("order-0001")["state"] == "done"
    assert jobs.create(video())["files"] == ["clip.mp4"] and not jobs.run_next()
    assert jobs.calls() == 1 and not (jobs.root / "order-0001" / "in").exists()
    assert jobs.file("order-0001", "clip.mp4").read_bytes() == b"result"
    assert jobs.file("order-0001", "../job.json") is None


def test_a_key_cannot_be_reused_for_another_request(jobs):
    jobs.create(video())
    with pytest.raises(api.BadRequest, match="different request"):
        jobs.create(video(prompt="he waves"))


@pytest.mark.parametrize("report,state,calls", [
    ('{"error":{"detail":"quota","charged":"no"}}', "failed", 2),
    ('{"error":{"detail":"lost","charged":"maybe"}}', "unknown", 1),
    ("", "unknown", 1),
])
def test_only_an_uncharged_failure_may_run_again(jobs, report, state, calls):
    (jobs.fake.parent / "gflow.exit").write_text("5")
    (jobs.fake.parent / "gflow.exit.json").write_text(report)
    jobs.create(video())
    jobs.run_next()
    assert jobs.get("order-0001")["state"] == state
    jobs.create(video())
    jobs.run_next()
    assert jobs.calls() == calls


def test_a_refusal_holds_every_later_job(jobs):
    (jobs.fake.parent / "gflow.exit").write_text("10")
    jobs.create(video())
    jobs.run_next()
    assert jobs.get("order-0001")["state"] == "failed" and jobs.health()["hold_seconds"] > 3 * 3600
    jobs.create(video(key="order-0002"))
    assert not jobs.run_next() and jobs.calls() == 1


def test_a_restart_never_repeats_a_running_video(jobs):
    job = jobs.create(video())
    jobs._save({**job, "state": "running"})
    again = api.Jobs(jobs.root, str(jobs.fake), gap=0)
    assert again.get("order-0001")["state"] == "unknown"
    again.create(video())
    assert not again.run_next()


def test_old_files_go_but_a_spent_key_stays(jobs):
    jobs.create(video())
    jobs.run_next()
    jobs.keep = -1
    jobs.clean()
    assert jobs.get("order-0001")["state"] == "done" and jobs.file("order-0001", "clip.mp4") is None


def test_commands():
    build = lambda images, **p: api.command("gflow", {**api.parse_request({"kind": "video", "prompt": "-go", **p})[0]}, images, "/o")
    assert build([("start", "a"), ("end", "b")], model="omni-1.2-flash", duration=6) == [
        "gflow", "video", "i2v", "--out-dir", "/o", "--initial-frame", "a", "--end-frame", "b",
        "--model", "omni-1.2-flash", "--duration", "6", "--json", "--", "-go"]
    assert build([("reference", "a")])[2] == "r2v" and build([])[2] == "t2v"
    image = api.parse_request({"kind": "image", "prompt": "x", "count": 2})[0]
    assert api.command("gflow", image, [("reference", "a")], "/o") == [
        "gflow", "image", "i2i", "--out", "/o", "--ref", "a", "--count", "2", "--json", "--", "x"]


@pytest.mark.parametrize("bad", [
    {}, {"kind": "video"}, {"kind": "image", "prompt": "x", "model": "veo-lite"}, {"kind": "image", "prompt": "x", "shell": 1},
    {"kind": "video", "prompt": "x", "images": [{"role": "end", "name": "a.png", "data": PNG}]},
    {"kind": "image", "prompt": "x", "images": [{"name": "a.svg", "data": PNG}]},
    {"kind": "image", "prompt": "x", "images": [{"name": "a.png", "data": "%"}]},
])
def test_bad_requests(bad):
    with pytest.raises(api.BadRequest):
        api.parse_request(bad)


def test_http(jobs):
    server = ThreadingHTTPServer(("127.0.0.1", 0), api.handler(jobs))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"

    def call(path, data=None):
        try:
            with urllib.request.urlopen(base + path, None if data is None else json.dumps(data).encode()) as reply:
                return reply.status, reply.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    assert call("/v1/jobs", video())[0] == 202
    jobs.run_next()
    assert json.loads(call("/v1/jobs/order-0001")[1]) == {"key": "order-0001", "state": "done", "files": ["clip.mp4"]}
    assert call("/v1/jobs/order-0001/files/clip.mp4") == (200, b"result")
    assert call("/v1/jobs/order-0001/files/..%2Fjob.json")[0] == 404 and call("/v1/jobs/nothing-here")[0] == 404
    assert call("/v1/jobs", {"kind": "x"})[0] == 400 and json.loads(call("/health")[1])["ok"]
    server.shutdown()
