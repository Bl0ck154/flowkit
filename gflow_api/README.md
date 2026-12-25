# gflow-api

A small HTTP job API for Google Flow images and videos, built on top of
[gflow-cli](https://github.com/ffroliva/gflow-cli).

Run it on the machine where `gflow` is signed in. Your other servers send a
prompt and photos, and download the finished file. They need no browser and no
Google session.

It is one Python file with no dependencies beyond Python 3.11+ and `gflow`.

## Why a job API

- **A request is never charged twice.** Every job has a `key`. Sending the same
  key again returns the same job. If the result is lost after Flow may have
  charged for it, the job becomes `unknown` and is never submitted again.
- **It stays within a calm pace.** Jobs run one at a time, 90 seconds apart.
  When Flow answers "unusual activity", nothing is sent for 3.5 hours. The API
  does not try to get around Flow's limits.
- **Photos are not kept.** Input images are deleted when the job ends, results
  after two days.

## Run

Install and sign in to `gflow` first, then:

```bash
python3 gflow_api.py
```

It listens on `127.0.0.1:8200`. `gflow-api.service` is an example systemd unit;
change the user and paths in it to yours.

> **The API has no authentication of its own.** Keep it on localhost and publish
> it through something that checks a token: a reverse proxy, a tunnel or a VPN.

| Variable | Default | Meaning |
| --- | --- | --- |
| `GFLOW_BIN` | `~/.local/bin/gflow` | the gflow executable |
| `GFLOW_API_ROOT` | `~/api` | where jobs and files are stored |
| `GFLOW_API_HOST`, `GFLOW_API_PORT` | `127.0.0.1`, `8200` | listen address |
| `GFLOW_API_GAP_SECONDS` | `90` | pause between jobs |

## Use

```bash
curl -s http://127.0.0.1:8200/v1/jobs -d "{
  \"key\": \"fox-0001\",
  \"kind\": \"video\",
  \"prompt\": \"The fox turns a page and looks up\",
  \"model\": \"veo-lite\",
  \"aspect\": \"16:9\",
  \"images\": [{\"role\": \"start\", \"name\": \"fox.jpg\", \"data\": \"$(base64 -w0 fox.jpg)\"}]
}"
```

```bash
curl -s http://127.0.0.1:8200/v1/jobs/fox-0001
```

```bash
curl -s -o fox.mp4 http://127.0.0.1:8200/v1/jobs/fox-0001/files/NAME_FROM_THE_JOB.mp4
```

| Field | Video | Image |
| --- | --- | --- |
| `model` | `veo-lite`, `omni-1.2-flash` | `nano2`, `nano2-lite`, `nano3` |
| `aspect` | `9:16`, `16:9` | `9:16`, `16:9`, `1:1`, `4:3`, `3:4` |
| `duration` | seconds, 3-15 (depends on the model) | |
| `resolution` | `360p`, `720p` | `1k`, `2k` |
| `count` | 1-4 | 1-4 |
| image `role` | `start`, `end`, or `reference` | `reference` |

A request may be up to 32 MB.

| State | Meaning |
| --- | --- |
| `queued`, `running` | wait and ask again |
| `done` | download `files` |
| `failed` | nothing was charged; send the same request again to retry |
| `unknown` | Flow may have charged, but there is no result; use a new key |

`GET /health` shows the queue and `hold_seconds`, the time left until Flow is
asked again after a refusal.

An 8 second Veo video usually takes one and a half to two minutes.

## Test

```bash
python3 -m pytest
```

Not affiliated with Google or gflow-cli. MIT license.
