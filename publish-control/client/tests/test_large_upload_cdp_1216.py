"""1.2.216: >50MB uploads go through CDP instead of the playwright driver.

The target element is handed to CDP by object identity: a per-call random
window property is installed with defineProperty (verified === el), read back
as a Runtime objectId, and passed to DOM.setFileInputFiles(objectId=...).
No DOM attribute and no fixed global name is used.
"""
import os

from agent.winport import publish_exec


class FakeHandle:
    def __init__(self, type_="file", accept="video/*", ok=True, top_ok=True):
        self.type = type_
        self.accept = accept
        self.ok = ok
        self.top_ok = top_ok
        self.calls = []

    def evaluate(self, script, arg=None):
        self.calls.append((script, arg))
        if "isConnected" in script and "defineProperty" in script:
            return {"ok": self.ok, "top_ok": self.top_ok,
                    "type": self.type, "accept": self.accept}
        return None


class FakeLocator:
    def __init__(self, handle):
        self.handle = handle

    def element_handle(self):
        return self.handle


class FakeSession:
    def __init__(self, object_id="obj-1", contexts=None, frame_tree=None):
        self.object_id = object_id
        self.contexts = contexts or []
        self.frame_tree = frame_tree
        self.handlers = {}
        self.sent = []
        self.detached = False

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def send(self, method, params=None):
        self.sent.append((method, params or {}))
        if method == "Runtime.enable":
            for ctx in self.contexts:
                for h in self.handlers.get("Runtime.executionContextCreated", []):
                    h({"context": ctx})
            return {}
        if method == "Page.getFrameTree":
            return {"frameTree": self.frame_tree or {}}
        if method == "Runtime.evaluate":
            res = {"objectId": self.object_id} if self.object_id else {}
            return {"result": res}
        return {}

    def detach(self):
        self.detached = True


class FakeContext:
    def __init__(self, session, frame_session=None):
        self.session = session
        self.frame_session = frame_session
        self.targets = []

    def new_cdp_session(self, target):
        self.targets.append(target)
        if getattr(target, "url", "").startswith("https://frame/"):
            if self.frame_session is None:
                raise RuntimeError("This frame does not have a separate CDP session")
            return self.frame_session
        return self.session


class FakeFrame:
    def __init__(self, url=""):
        self.url = url


class FakePage:
    def __init__(self, frames, context):
        self.frames = list(frames)
        self.context = context


def make_driver(frames=None, pick=None, handle=None, frame_session=None):
    session = FakeSession()
    context = FakeContext(session, frame_session=frame_session)
    page = FakePage(frames or [FakeFrame("https://creator/main")], context)
    driver = object.__new__(publish_exec.PlaywrightDriver)
    driver._page = page
    driver._upload_input_pick = pick or {"frame": 0}
    return driver, session, context, handle or FakeHandle()


def _rejects(driver, session, handle, code):
    try:
        driver._set_input_files_cdp(FakeLocator(handle), "C:/tmp/big.mp4")
    except RuntimeError as exc:
        assert code in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected RuntimeError")
    assert not any(m == "DOM.setFileInputFiles" for m, _ in session.sent)


def test_large_upload_uses_cdp_object_id_and_local_path():
    driver, session, context, handle = make_driver()
    media = "C:/tmp/big.mp4"
    driver._set_input_files_cdp(FakeLocator(handle), media)

    assert len(context.targets) == 1
    sent = dict(session.sent)["DOM.setFileInputFiles"]
    assert sent["objectId"] == "obj-1"
    assert "nodeId" not in sent
    assert sent["files"] == [os.path.abspath(media)]
    assert session.detached is True
    install_calls = [s for s, _ in handle.calls if "defineProperty" in s]
    assert install_calls
    assert all("setAttribute" not in s and "removeAttribute" not in s
               for s, _ in handle.calls)
    # per-call random key, not a fixed global name
    keys = [a for _, a in handle.calls if a]
    assert keys and all(k.startswith("__winport_up_") for k in keys)


def test_missing_object_id_raises_input_missing():
    driver, session, _, handle = make_driver()
    session.object_id = None
    _rejects(driver, session, handle, "cdp_input_missing")


def test_non_file_handle_is_rejected():
    driver, session, _, handle = make_driver(handle=FakeHandle(type_="text"))
    _rejects(driver, session, handle, "cdp_handle_not_file_input")


def test_install_failure_raises_input_missing():
    driver, session, _, handle = make_driver(handle=FakeHandle(ok=False))
    _rejects(driver, session, handle, "cdp_input_missing")


def test_child_frame_without_separate_session_never_falls_back_to_main():
    main = FakeFrame("https://creator/main")
    child = FakeFrame("https://frame/child")
    driver, session, context, handle = make_driver(
        frames=[main, child], pick={"frame": 1},
        handle=FakeHandle(top_ok=False), frame_session=None)
    _rejects(driver, session, handle, "cdp_frame_missing")
    assert child in context.targets


def test_cross_origin_frame_falls_back_to_page_session_context():
    main = FakeFrame("https://creator/main")
    child = FakeFrame("https://frame/child")
    session = FakeSession(
        contexts=[{"id": 77, "auxData": {"frameId": "F1", "isDefault": True}}],
        frame_tree={"frame": {"id": "F0", "url": main.url},
                    "childFrames": [{"frame": {"id": "F1", "url": child.url}}]})
    context = FakeContext(session, frame_session=None)
    page = FakePage([main, child], context)
    driver = object.__new__(publish_exec.PlaywrightDriver)
    driver._page = page
    driver._upload_input_pick = {"frame": 1}
    handle = FakeHandle(top_ok=False)
    driver._set_input_files_cdp(FakeLocator(handle), "C:/tmp/big.mp4")
    evals = [p for m, p in session.sent if m == "Runtime.evaluate"]
    assert evals and evals[0].get("contextId") == 77
    sent = dict(session.sent)["DOM.setFileInputFiles"]
    assert sent["objectId"] == "obj-1"


def test_threshold_stays_below_playwright_limit():
    assert publish_exec.LARGE_UPLOAD_CDP_BYTES < 50 * 1000 * 1000
