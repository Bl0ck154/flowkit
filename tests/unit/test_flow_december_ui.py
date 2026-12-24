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


MEDIA_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
WORKFLOW = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
ACCEPTED = [[[WORKFLOW, None, None, ["title"], PROJECT]], [[MEDIA_ID, PROJECT, WORKFLOW]]]


def test_submitted_image_id_is_the_media_not_the_workflow():
    assert fb.read_submitted_image_id(ACCEPTED, PROJECT) == MEDIA_ID
    assert fb.read_submitted_image_id([[WORKFLOW, None]], PROJECT) is None


def image_client(monkeypatch, answers):
    from agent.services import flow_client as module

    client = module.FlowClient()
    submits = []

    async def submit(rpcid, *_args, **_kw):
        submits.append(rpcid)
        return ACCEPTED

    async def media(media_id):
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return fb.MediaUrls(media_id=media_id, image=answer)

    async def no_sleep(_s):
        pass

    client._batch_payload, client._batch_media_urls = submit, media
    monkeypatch.setattr(module.asyncio, "sleep", no_sleep)
    return module, client, submits


async def test_accepted_image_is_awaited_and_submitted_once(monkeypatch):
    url = f"https://{fb.MEDIA_HOST}/image/{MEDIA_ID}?sig=x"
    _, client, submits = image_client(
        monkeypatch, [fb.RpcError(fb.RPC_MEDIA, [5]), None, url])
    result = await client.generate_images("fox", PROJECT)
    assert result["data"]["media"][0]["image"]["generatedImage"] == {"mediaId": MEDIA_ID, "fifeUrl": url}
    assert submits == [fb.RPC_GEN_IMAGE]


async def test_image_that_never_finishes_reports_its_id(monkeypatch):
    module, client, submits = image_client(monkeypatch, [None])
    monkeypatch.setattr(module, "IMAGE_READY_TIMEOUT_S", 0.05)
    result = await client.generate_images("fox", PROJECT)
    assert MEDIA_ID in result["error"] and "not ready" in result["error"]
    assert submits == [fb.RPC_GEN_IMAGE]


class PickerPage:
    """Flow's asset picker: the old asset stays active after an upload."""

    def __init__(self, uploading_polls=2, selectable=True):
        self.polls, self.selectable = uploading_polls, selectable
        self.active, self.wanted = "old", None

    def locator(self, selector):
        assert selector == "button.asset-item:visible"
        return self

    def filter(self, *, has_text):
        self.wanted = has_text
        return self

    @property
    def first(self):
        return self

    async def count(self):
        return 1

    async def inner_text(self):
        self.polls -= 1
        return f"Uploading {self.wanted}" if self.polls >= 0 else self.wanted

    async def click(self):
        assert self.polls < 0, "clicked while still uploading"
        if self.selectable:
            self.active = self.wanted

    async def get_attribute(self, _name):
        return "asset-item asset-item-active" if self.active == self.wanted else "asset-item"

    async def wait_for_timeout(self, _ms):
        pass


async def test_upload_selects_its_own_tile_not_the_preselected_one():
    page = PickerPage()
    await pw._select_uploaded_asset(page, "new.jpg")
    assert page.active == "new.jpg"


async def test_unselected_upload_is_an_error_not_a_wrong_image():
    with pytest.raises(RuntimeError, match="did not select"):
        await pw._select_uploaded_asset(PickerPage(selectable=False), "new.jpg")


class FramePage:
    def __init__(self, attaches=True):
        self.empty, self.filled, self.attaches = ["Start", "End"], [], attaches

    def locator(self, selector):
        page = self
        items = self.empty if "empty-chip" in selector else self.filled

        class Chip:
            def __init__(self, at):
                self.at = at

            async def click(self):
                if page.attaches:
                    page.filled.append(items.pop(self.at))

        class Chips:
            first, last = Chip(0), Chip(-1)

            async def count(self):
                return len(items)

        return Chips()

    async def wait_for_timeout(self, _ms):
        pass


async def test_end_frame_uses_the_end_slot_after_start_is_filled(monkeypatch):
    async def select(*_a, **_k):
        pass

    monkeypatch.setattr(pw, "cached_uploaded_media_path", lambda _id: None)
    monkeypatch.setattr(pw, "_select_existing_media", select)
    page, spec = FramePage(), SimpleNamespace(project_id=PROJECT)
    await pw._attach_frame(page, spec, "a", 0)
    await pw._attach_frame(page, spec, "b", 1)
    assert page.filled == ["Start", "End"]
    with pytest.raises(RuntimeError, match="did not attach"):
        await pw._attach_frame(FramePage(attaches=False), spec, "a", 0)


@pytest.mark.parametrize("control", [".hover-icon-overlay", ".disabled-icon-container"])
async def test_leftover_media_is_cleared_whether_active_or_greyed_out(control):
    chips = ["left", "over"]

    class Overlay:
        def __init__(self, found):
            self.found, self.first = found, self

        async def count(self):
            return int(self.found)

        async def click(self):
            chips.pop()

    class Chip:
        def locator(self, selector):
            return Overlay(control in selector.split(", "))

    class Page:
        first = Chip()

        def locator(self, _selector):
            return self

        async def count(self):
            return len(chips)

        async def wait_for_timeout(self, _ms):
            pass

    await pw._clear_selected_media(Page())
    assert chips == []
