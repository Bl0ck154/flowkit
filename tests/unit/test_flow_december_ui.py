"""Flow's December 2026 image composer: renamed models and a second submit RPC."""
import json
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from agent.services import flow_batch as fb
from agent.services import flow_playwright_generation as pw
from agent.services import image_capabilities
from agent.services.flow_payload_drift import compare_and_record
from agent.services.flow_ui_generation import image_model_labels
from agent.services.omni_model_versions import matches_model_label

PROJECT = "11111111-2222-3333-4444-555555555555"
MENU = ["🍌 Nano Banana 2 Lite", "🍌 Nano Banana 2.1", "🍌 Nano Banana 3"]


class FakeButton:
    def __init__(self, page, text, *, trigger=False, checked=None):
        self.page, self.text, self.trigger, self.checked = page, text, trigger, checked

    async def is_visible(self):
        return True

    async def inner_text(self):
        return self.text

    async def get_attribute(self, name):
        return {True: "true", False: "false"}.get(self.checked)

    async def click(self):
        self.page.clicked.append("open" if self.trigger else self.text)


class FakeList:
    def __init__(self, items):
        self.items = items

    def filter(self, **_):
        return self

    async def count(self):
        return len(self.items)

    def nth(self, index):
        return self.items[index]


class FakePage:
    def __init__(self, shown="🍌 Nano Banana 2.1", menu=MENU, radios=()):
        self.clicked = []
        self.trigger = FakeButton(self, shown + "\narrow_drop_down", trigger=True)
        self.menu = [FakeButton(self, text) for text in menu]
        self.radios = [FakeButton(self, t, checked=c) for t, c in radios]

    def locator(self, selector, **_):
        if selector == "button":
            return FakeList([self.trigger])
        if "menuitem" in selector:
            return FakeList(self.menu)
        if "radio" in selector:
            return FakeList(self.radios)
        return FakeList([])

    async def wait_for_timeout(self, _ms):
        pass


def test_image_labels_match_exactly():
    assert matches_model_label("🍌 Nano Banana 3\narrow_drop_down", "Nano Banana 3")
    assert not matches_model_label("🍌 Nano Banana 2 Lite", "Nano Banana 2")
    assert not matches_model_label("🍌 Nano Banana 2.1", "Nano Banana 2")
    assert matches_model_label("Veo 3.1 - Lite", "Veo 3.1 - Lite")


@pytest.mark.parametrize("model,expected", [
    ("GEM_PIX_2", "🍌 Nano Banana 3"),
    ("PAPER_VOLCANO", "🍌 Nano Banana 3"),
    ("BELUGA_THINKING_HIGH", "🍌 Nano Banana 2.1"),
    ("NARWHAL", "🍌 Nano Banana 2.1"),
    ("HARBOR_SEAL", "🍌 Nano Banana 2 Lite"),
])
async def test_wire_ids_pick_the_current_menu_entry(model, expected):
    page = FakePage(shown="🍌 Something Nano Banana")
    await pw._select_model(page, image_model_labels(model))
    assert page.clicked == ["open", expected]


async def test_original_label_wins_where_flow_still_offers_it():
    page = FakePage(menu=[*MENU, "🍌 Nano Banana Pro"])
    await pw._select_model(page, image_model_labels("GEM_PIX_2"))
    assert page.clicked[-1] == "🍌 Nano Banana Pro"


async def test_missing_model_error_lists_what_flow_offers():
    with pytest.raises(RuntimeError, match="not found: Veo 9.*Nano Banana 2.1"):
        await pw._select_model(FakePage(), "Veo 9")


def test_unmapped_image_model_fails_instead_of_substituting():
    with pytest.raises(RuntimeError, match="UI_GENERATION_UNSUPPORTED.*FUTURE_BANANA"):
        image_model_labels("FUTURE_BANANA")


def test_nano_banana_3_nickname():
    assert fb.resolve_image_model("NANO_BANANA_3") == "PAPER_VOLCANO"


async def test_native_resolution_is_pinned_when_offered():
    page = FakePage(radios=[("1k", False), ("2k", True)])
    await pw._select_optional_radio(page, "1k")
    assert page.clicked == ["1k"]


async def test_native_resolution_is_optional():
    page = FakePage(radios=[("x1", True)])
    await pw._select_optional_radio(page, "1k")
    assert page.clicked == []


@pytest.mark.parametrize("wire", ["ogiZ0b", "Z9cAtf"])
def test_image_payload_is_read_from_either_rpc(wire):
    url = f"https://{fb.MEDIA_HOST}/image/{PROJECT}?sig=x"
    body = ")]}'\n" + json.dumps([["wrb.fr", wire, json.dumps([None, [[PROJECT, url]]]), None, None, None, "generic"]])
    images = fb.read_images(fb.first_payload(body, fb.RPC_GEN_IMAGE))
    assert [i.media_id for i in images] == [PROJECT]


def test_video_rpc_does_not_accept_the_image_variant():
    body = ")]}'\n" + json.dumps([["wrb.fr", "Z9cAtf", "[]", None, None, None, "generic"]])
    with pytest.raises(fb.FlowBatchError):
        fb.first_payload(body, fb.RPC_GEN_VIDEO)


def test_generation_url_matcher_covers_both_image_rpcs():
    base = "https://flow.google.com/_/X/data/batchexecute?rpcids="
    assert pw._is_generation_url(base + "ogiZ0b&hl=en", fb.RPC_GEN_IMAGE)
    assert pw._is_generation_url(base + "Z9cAtf&hl=en", fb.RPC_GEN_IMAGE)
    assert not pw._is_generation_url(base + "nzlxg&hl=en", fb.RPC_GEN_IMAGE)
    assert not pw._is_generation_url(base + "Z9cAtf&hl=en", fb.RPC_GEN_VIDEO)


def test_drift_reports_the_variant_without_bogus_field_diffs():
    expected = fb.image_request("fox", PROJECT)
    actual = urlencode({"f.req": fb.build_envelope("Z9cAtf", [[["fox"]]])})
    report = compare_and_record(fb.RPC_GEN_IMAGE, expected, actual, spec=SimpleNamespace(prompt="fox"))
    assert report["rpc_variant"] == "Z9cAtf"
    assert report["detected"] is False and report["differences"] == []


async def test_empty_model_discovery_is_not_cached(monkeypatch):
    async def no_targets():
        return []

    monkeypatch.setattr(image_capabilities, "_cache", None)
    monkeypatch.setattr(image_capabilities, "_targets", no_targets)
    assert await image_capabilities.discover_frontend_image_models() == set()
    assert image_capabilities._cache is None


async def test_veo_without_resolution_control_configures(monkeypatch):
    """Veo 3.1 Lite's frame mode has no 720p radio (live, 24 December 2026)."""
    seen = []

    def record(name):
        async def call(_page, *args, **_kw):
            seen.append((name, args))
            return FakeButton(FakePage(), "settings")
        return call

    for name in ("_open_settings", "_click_radio_icon", "_select_model", "_click_radio_text",
                 "_clear_selected_media", "_attach_frame", "_set_prompt"):
        monkeypatch.setattr(pw, name, record(name))
    page = FakePage(radios=[("x1", True), ("x2", False)])
    freq = fb.video_request("pan", PROJECT, PROJECT, model="veo_3_1_i2v_lite")
    await pw._configure(page, pw.parse_generation_spec(fb.RPC_GEN_VIDEO, freq))
    assert [a for n, a in seen if n == "_click_radio_text"] == [("x1",)]
    assert page.clicked == []


class ConsentPage:
    """Only the dialog; records which of its buttons is pressed."""

    def __init__(self, shown):
        self.shown, self.pressed, self.keyboard = shown, [], self

    def locator(self, selector):
        assert selector == "flow-upload-consent-dialog:visible"
        page = self

        class Button:
            async def click(self):
                page.pressed.append("Cancel")

        class Dialog:
            async def count(self):
                return int(page.shown)

            def locator(self, selector):
                assert selector == "button"
                return SimpleNamespace(first=Button())

        return SimpleNamespace(first=Dialog())

    async def wait_for_timeout(self, _ms):
        pass

    async def press(self, key):
        self.pressed.append(key)


async def test_upload_consent_is_declined_and_reported():
    page = ConsentPage(shown=True)
    with pytest.raises(RuntimeError, match="FLOW_UPLOAD_CONSENT_REQUIRED"):
        await pw._require_upload_consent(page)
    assert page.pressed == ["Cancel", "Escape"]


async def test_no_consent_dialog_is_a_no_op():
    page = ConsentPage(shown=False)
    await pw._require_upload_consent(page)
    assert page.pressed == []
