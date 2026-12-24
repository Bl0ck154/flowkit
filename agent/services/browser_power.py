"""Opt-in power management of the dedicated persistent FlowKit browser."""
import asyncio
import logging
import os
import time
from pathlib import Path

log = logging.getLogger(__name__)
UNIT = "flowkit-chrome.service"
ENABLED = os.getenv("FLOWKIT_BROWSER_IDLE_ENABLED") == "1"
IDLE_SECONDS = max(60, int(os.getenv("FLOWKIT_BROWSER_IDLE_SECONDS", "900")))
MARKER = Path("/var/lib/flowkit/browser-sleeping")


def needs_browser(path, method, query):
    if path == "/health":
        return query.get("wake") == "1"
    if method == "OPTIONS" or path == "/api/flow/browser-sleep":
        return False
    return (path.startswith("/api/flow/") or
            (path.startswith("/api/ext/") and path != "/api/ext/callback") or
            (method == "POST" and path in ("/api/projects", "/api/test-direct")))


class BrowserPower:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.last = time.monotonic()
        self.active = 0

    @property
    def sleeping(self):
        return ENABLED and MARKER.is_file()

    async def command(self, *args):
        p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                  stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(p.communicate(), 30)
        except asyncio.TimeoutError:
            p.kill()
            await p.wait()
            raise RuntimeError("Browser control timed out")
        return p.returncode, out.decode(errors="replace").strip(), err.decode(errors="replace").strip()

    async def systemctl(self, verb):
        return await self.command("/usr/bin/systemctl", "--no-ask-password", verb, UNIT)

    async def wake(self):
        if not ENABLED:
            return
        from agent.services.flow_client import get_flow_client
        from agent.services.browser_session import ensure_flow_session
        async with self.lock:
            self.last = time.monotonic()
            client = get_flow_client()
            if client.connected and not self.sleeping:
                return
            MARKER.unlink(missing_ok=True)
            rc, _, err = await self.systemctl("start")
            if rc:
                raise RuntimeError("Browser start failed: " + err[:200])
            deadline = time.monotonic() + 35
            while not client.connected and time.monotonic() < deadline:
                await asyncio.sleep(.5)
            if not client.connected:
                raise RuntimeError("Browser extension did not connect")
            session = await ensure_flow_session(wait_s=3)
            if not session.get("signedIn"):
                raise RuntimeError("Flow browser requires interactive login")
            self.last = time.monotonic()
            log.info("FlowKit browser awakened")

    async def busy(self):
        from agent.db import crud
        from agent.config import DEFAULT_PROVIDER
        from agent.worker.processor import get_worker_controller
        from agent.services.flow_client import get_flow_client
        from agent.services import remote_flow_worker
        if self.active or get_worker_controller().active_count or get_flow_client()._pending or remote_flow_worker.status().get("pending"):
            return True, False
        for state in ("PENDING", "PROCESSING"):
            rows = await crud.list_requests(status=state)
            if any((r.get("provider") or DEFAULT_PROVIDER).strip().lower() == "flow" for r in rows):
                return True, True
        for state in ("QUEUED", "CLAIMED", "RUNNING"):
            if await crud.list_provider_jobs(provider="flow", status=state, limit=1):
                return True, True
        return False, False

    async def sleep(self, force=False):
        if not ENABLED:
            return False
        async with self.lock:
            if self.sleeping:
                return True
            if not force and time.monotonic() - self.last < IDLE_SECONDS:
                return False
            busy, _ = await self.busy()
            if busy:
                self.last = time.monotonic()
                return False
            rc, out, _ = await self.command("/usr/bin/ss", "-Htn", "state", "established",
                                            "( sport = :5902 or sport = :6082 or sport = :9224 )")
            if rc or out or self.active:
                return False
            # Mark intentional sleep before stopping; never mark a failed unit healthy.
            MARKER.touch(mode=0o600)
            try:
                rc, _, err = await self.systemctl("stop")
                if rc:
                    raise RuntimeError("Browser stop failed: " + err[:200])
                _, state, _ = await self.systemctl("is-active")
                if state != "inactive":
                    raise RuntimeError("Unexpected browser state: " + state)
            except BaseException:
                MARKER.unlink(missing_ok=True)
                raise
            log.info("FlowKit browser sleeping")
            return True

    async def run(self):
        if not ENABLED:
            return
        from agent.services.flow_client import get_flow_client
        while True:
            try:
                busy, queued = await self.busy()
                if busy:
                    self.last = time.monotonic()
                    if queued and not get_flow_client().connected:
                        await self.wake()
                elif self.sleeping:
                    # An operator may have manually started the browser.
                    if get_flow_client().connected:
                        MARKER.unlink(missing_ok=True)
                        self.last = time.monotonic()
                else:
                    await self.sleep()
            except Exception:
                log.exception("FlowKit browser idle controller")
            await asyncio.sleep(15)


browser_power = BrowserPower()
