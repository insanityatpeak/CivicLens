"""Phone-sized browser checks: upload shrinking, layout and the full flow on an emulated iPhone and Pixel.

Uses the labeled demonstration fallback, so no AI key is needed and nothing here measures model quality.
Run one phone with: pytest e2e -k iphone
"""
import io
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PHONES = {"iphone": "iPhone 13", "pixel": "Pixel 7"}
ORIENTATION, MAKE, GPS_IFD = 274, 271, 0x8825

# Records what the page uploads (in the page, because WebKit hides file bodies from Playwright), then lets the request through.
RECORD_UPLOAD = """(() => {
  const real = window.fetch;
  window.fetch = async (url, opts) => {
    if (String(url).includes("/api/analyze") && opts.body.get("file")) {
      const f = opts.body.get("file");
      const head = new TextDecoder("latin1").decode((await f.arrayBuffer()).slice(0, 4000));
      const img = new Image(); img.src = URL.createObjectURL(f);
      const ok = await img.decode().then(() => true, () => false);
      window.__upload = { ok, w: img.naturalWidth, h: img.naturalHeight, bytes: f.size, exif: head.includes("Exif") };
    }
    return real(url, opts);
  };
})()"""


def _jpeg(img: Image.Image, exif: Image.Exif | None = None, quality: int = 85) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality, **({"exif": exif} if exif else {}))
    return buf.getvalue()


def _camera_exif(orientation: int = 1) -> Image.Exif:
    e = Image.Exif()
    e[ORIENTATION] = orientation
    e[MAKE] = "TestPhone"
    e.get_ifd(GPS_IFD)[1] = "N"
    return e


@pytest.fixture(scope="session")
def base_url():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "civiclens.web.server:app", "--app-dir", "src", "--port", str(port), "--log-level", "warning"],
        cwd=ROOT, env={**os.environ, "CIVICLENS_PROVIDER": "mock"})
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(url + "/healthz", timeout=1).close()
                break
            except OSError:
                assert proc.poll() is None, "server exited during startup"
                time.sleep(0.2)
        else:
            pytest.fail("server did not start")
        yield url
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.fixture(scope="session", params=PHONES, ids=list(PHONES))
def phone(request):
    with sync_playwright() as p:
        device = dict(p.devices[PHONES[request.param]])
        browser = getattr(p, device.pop("default_browser_type")).launch()
        yield browser, device
        browser.close()


@pytest.fixture()
def page(phone, base_url):
    browser, device = phone
    ctx = browser.new_context(**device)
    ctx.add_init_script(RECORD_UPLOAD)
    ctx.route("**/*", lambda r: r.continue_() if r.request.url.startswith((base_url, "blob:", "data:")) else r.abort())  # no web fonts
    pg = ctx.new_page()
    pg.set_default_timeout(20_000)
    errors: list[str] = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(base_url)
    pg.locator("[data-act=camera]").wait_for()
    yield pg
    ctx.close()
    assert not errors


def _take_photo(page, data: bytes) -> None:
    with page.expect_file_chooser() as fc:
        page.locator("[data-act=camera]").tap()
    assert fc.value.element.get_attribute("capture") == "environment"
    fc.value.set_files({"name": "p.jpg", "mimeType": "image/jpeg", "buffer": data})
    page.locator("[data-act=analyze]").first.tap()


def _assert_fits(page) -> None:
    assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0, "page scrolls sideways"
    small = page.evaluate("""[...document.querySelectorAll("input:not([type=checkbox]),textarea,select")]
        .filter((e) => e.offsetParent && parseFloat(getComputedStyle(e).fontSize) < 16).map((e) => e.id)""")
    assert small == [], "text under 16px makes iPhones zoom in on focus"


def _photo(kind: str) -> bytes:
    if kind == "48mp":  # over the server's 40 MP limit
        return _jpeg(Image.new("RGB", (8064, 6048), "#777"), _camera_exif())
    if kind == "over-10mb":  # over the server's upload cap
        data = _jpeg(Image.effect_noise((4000, 3000), 60).convert("RGB"), _camera_exif(), quality=95)
        assert len(data) > 10 * 1024 * 1024
        return data
    if kind == "sideways":  # stored portrait, tagged to display as landscape
        return _jpeg(Image.new("RGB", (1500, 2000), "#777"), _camera_exif(orientation=6))
    return _jpeg(Image.new("RGB", (800, 600), "#777"), _camera_exif())


@pytest.mark.parametrize(("kind", "size"), [
    ("48mp", (1568, 1176)), ("over-10mb", (1568, 1176)), ("sideways", (1568, 1176)), ("small", (800, 600))])
def test_photo_is_shrunk_and_stripped_before_upload(page, kind, size):
    _take_photo(page, _photo(kind))
    page.locator("#loc").wait_for()  # the server accepted it
    up = page.evaluate("window.__upload")
    assert (up["w"], up["h"]) == size
    assert not up["exif"] and up["bytes"] < 3 * 1024 * 1024


def test_unreadable_photo_gets_a_clear_error(page):
    _take_photo(page, b"not an image" * 100)
    assert "could not be read as an image" in page.locator("[role=alert]").first.inner_text()


def test_full_flow_fits_the_screen(page):
    _assert_fits(page)
    _take_photo(page, _photo("small"))
    page.locator("#loc").wait_for()
    _assert_fits(page)
    page.locator("#loc").fill("MG Road, near the bus stop")
    page.locator("button[type=submit]").last.tap()
    page.locator("[data-act=copy]").wait_for()
    _assert_fits(page)
    assert "MG Road, near the bus stop" in page.locator("#main").inner_text()
    with page.expect_download() as dl:
        page.locator("[data-act=dl-txt]").tap()
    assert dl.value.suggested_filename == "complaint_draft.txt"
    page.locator("[data-translate=hi]").tap()
    page.locator("[data-translate=hi][aria-pressed=true]").wait_for()
    page.locator("[data-act=copy]").wait_for()
    assert "शिकायत" in page.locator("#main").inner_text()
    _assert_fits(page)
