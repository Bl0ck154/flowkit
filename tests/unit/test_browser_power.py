import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path
from tempfile import TemporaryDirectory
from agent.services import browser_power as bp


class BrowserPowerTests(unittest.IsolatedAsyncioTestCase):
    def test_routes(self):
        self.assertFalse(bp.needs_browser("/health", "GET", {}))
        self.assertTrue(bp.needs_browser("/health", "GET", {"wake":"1"}))
        self.assertTrue(bp.needs_browser("/api/flow/generate-image", "POST", {}))
        self.assertFalse(bp.needs_browser("/api/ext/callback", "POST", {}))
        self.assertFalse(bp.needs_browser("/api/flow/browser-sleep", "POST", {}))
        self.assertFalse(bp.needs_browser("/api/flow/status", "OPTIONS", {}))

    async def test_sleep_guard_and_marker(self):
        with TemporaryDirectory() as d, patch.object(bp, "ENABLED", True), patch.object(bp, "MARKER", Path(d)/"sleep"):
            power = bp.BrowserPower()
            power.busy = AsyncMock(return_value=(True, False))
            power.command = AsyncMock(return_value=(0,"",""))
            power.systemctl = AsyncMock(side_effect=[(0,"",""),(3,"inactive","")])
            self.assertFalse(await power.sleep(force=True))
            power.systemctl.assert_not_called()
            power.busy.return_value = (False, False)
            self.assertFalse(await power.sleep())
            power.command.return_value=(0,"active vnc","")
            self.assertFalse(await power.sleep(force=True))
            power.command.return_value=(0,"","")
            self.assertTrue(await power.sleep(force=True))
            self.assertTrue(power.sleeping)

    async def test_failed_stop_not_sleeping(self):
        with TemporaryDirectory() as d, patch.object(bp,"ENABLED",True), patch.object(bp,"MARKER",Path(d)/"sleep"):
            power=bp.BrowserPower()
            power.busy=AsyncMock(return_value=(False,False))
            power.command=AsyncMock(return_value=(0,"",""))
            power.systemctl=AsyncMock(return_value=(1,"","failed"))
            with self.assertRaises(RuntimeError):
                await power.sleep(force=True)
            self.assertFalse(power.sleeping)
