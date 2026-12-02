import struct
import threading
import time

import objc
import CoreAudio as CA
from Foundation import NSBundle

from backend import notifications
from backend.config import read_config

# 2s latency before noticing a meeting started is imperceptible for this —
# nobody needs millisecond responsiveness for "someone joined a call" — and
# polling turned out dramatically simpler and lower-risk than the originally
# planned push-based AudioObjectAddPropertyListener callback: that needs a
# real C function pointer marshaled through PyObjC, historically one of the
# trickier things to get right there. A full poll (enumerate every audio
# process CoreAudio knows about + check each one) measured at ~30ms on this
# machine — negligible at a 2s interval.
POLL_INTERVAL_SECONDS = 2

# A real meeting keeps the mic open for a long time. Dictation, a Siri
# command or a quick voice message holds it for a few seconds, so an app has
# to keep using the mic this long before it counts as a meeting.
SUSTAINED_SECONDS = 20
# Muting and unmuting inside a meeting app can close and reopen its mic
# stream, so a short gap doesn't end the "session".
GAP_GRACE_SECONDS = 15
# After alerting about an app, stay quiet about it for a while, even if it
# stops and starts again.
COOLDOWN_SECONDS = 600
# Apple's own processes (Siri, dictation, accessibility, audio daemons) use
# the mic constantly without being meetings. These are the Apple ones that
# can be.
APPLE_MEETING_APPS = {"com.apple.FaceTime", "com.apple.Safari"}
# Helper processes report ids like "com.google.Chrome.helper"; the alert and
# the ignore list should talk about the app, not its helper.
_HELPER_SUFFIX = ("helper", "renderer", "gpu", "modulehost", "notificationcenter", "plugin")

_poll_timer = None
_own_bundle_id = None
_window = None


def _own_bundle_identifier():
    global _own_bundle_id
    if _own_bundle_id is None:
        try:
            _own_bundle_id = NSBundle.mainBundle().bundleIdentifier() or ""
        except Exception:
            _own_bundle_id = ""
    return _own_bundle_id


def _get_property_bytes(object_id, selector):
    # b"" (not None) for the empty qualifier data below — confirmed
    # directly: None raises "TypeError: converting to a C array" even when
    # its paired size argument is 0, b"" doesn't.
    addr = CA.AudioObjectPropertyAddress(selector, CA.kAudioObjectPropertyScopeGlobal, CA.kAudioObjectPropertyElementMain)
    status, size = CA.AudioObjectGetPropertyDataSize(object_id, addr, 0, b"", None)
    if status != 0 or size == 0:
        return None
    buf = bytearray(size)
    status, _, data = CA.AudioObjectGetPropertyData(object_id, addr, 0, b"", size, buf)
    return bytes(data) if status == 0 else None


def _process_ids():
    raw = _get_property_bytes(CA.kAudioObjectSystemObject, CA.kAudioHardwarePropertyProcessObjectList)
    if not raw:
        return []
    count = len(raw) // 4
    return struct.unpack(f"{count}I", raw)


def _bundle_id_for(pid):
    raw = _get_property_bytes(pid, CA.kAudioProcessPropertyBundleID)
    if not raw or len(raw) != 8:
        return None
    ptr = struct.unpack("Q", raw)[0]
    if not ptr:
        return None
    try:
        # The property value is a CFStringRef — a plain pointer as far as
        # AudioObjectGetPropertyData is concerned, bridged back to a real
        # string via objc.objc_object (confirmed directly against real
        # process bundle IDs, e.g. "com.google.Chrome.helper").
        return str(objc.objc_object(c_void_p=ptr))
    except Exception:
        return None


def _is_running_input(pid):
    raw = _get_property_bytes(pid, CA.kAudioProcessPropertyIsRunningInput)
    return bool(struct.unpack("I", raw)[0]) if raw else False


def _click_record_button():
    try:
        # Reuse the exact same click path a real user's Record click takes
        # (respects the current recording state, so this can't accidentally
        # stop an already-running recording) rather than duplicating
        # startRecording()'s own guard logic here.
        _window.evaluate_js(
            "if (typeof recording !== 'undefined' && !recording) "
            "{ document.getElementById('recordBtn').click(); }"
        )
    except Exception:
        pass


def _on_start_recording_clicked():
    # NSUserNotificationCenterDelegate callbacks fire on the main thread —
    # confirmed the hard way, this caused a real deadlock.
    # window.evaluate_js() internally does its own AppHelper.callAfter(...)
    # to hop onto the main thread, then blocks the *calling* thread on a
    # semaphore waiting for that scheduled call to run and release it.
    # Called directly from here (already on the main thread), the
    # semaphore-wait blocks the only thread that could ever run the
    # callAfter-scheduled call that would release it — exactly the
    # "spinning wheel, force quit" that happened. window.hide()/show()
    # don't have this problem (fire-and-forget callAfter, no wait) — only
    # evaluate_js does, since it's the only one built to return a value.
    # Dispatching to a plain background thread first sidesteps it entirely:
    # evaluate_js's blocking wait is safe from any thread that isn't the
    # one the callAfter callback itself needs to run on.
    if _window is None:
        return

    # Show the window before clicking Record, not after — a hidden window's
    # WKWebView is occluded, and WebKit throttles/suspends an occluded
    # page's JS execution and live media capture. Real evidence: clicking
    # this notification action while the window stayed hidden recorded
    # several minutes of near-silent mic audio before actually picking up
    # properly, only once the window was manually opened. Calling
    # show_window() here (main thread, fire-and-forget — see above) before
    # dispatching the click means recording only actually starts once the
    # webview is genuinely visible, instead of starting "blind" and hoping
    # capture works while occluded.
    from backend import menubar

    menubar.show_window()
    threading.Thread(target=_click_record_button, daemon=True).start()


notifications.register_action("meeting_detected", _on_start_recording_clicked)


def _notify_meeting_detected(app_name):
    notifications.deliver(
        "meeting_detected",
        "Meeting detected",
        f"{app_name} has been using your microphone. Start recording in Recap?",
        action_title="Start Recording",
    )


def base_app_id(bundle_id):
    """com.hnc.Discord.helper.Renderer -> com.hnc.Discord"""
    parts = bundle_id.split(".")
    while len(parts) > 3 and parts[-1].lower() in _HELPER_SUFFIX:
        parts.pop()
    return ".".join(parts)


def is_system_noise(app_id):
    return app_id.startswith("com.apple.") and app_id not in APPLE_MEETING_APPS


def friendly_name(app_id):
    """The name people know the app by (e.g. "Discord"), falling back to the
    last part of its id."""
    try:
        from AppKit import NSRunningApplication

        apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(app_id)
        if apps and apps[0].localizedName():
            return str(apps[0].localizedName())
    except Exception:
        pass
    return app_id.split(".")[-1]


def _is_ignored(app_id, name, ignored_list):
    needle_pool = (app_id.lower(), (name or "").lower())
    return any(item and any(item in hay for hay in needle_pool) for item in ignored_list)


class MeetingTracker:
    """Decides, from a stream of "which apps are using the mic right now"
    snapshots, which apps just turned out to be in a meeting. Kept free of
    any CoreAudio or UI calls so the timing rules can be tested on their own."""

    def __init__(self):
        self.active_since = {}
        self.last_seen = {}
        self.alerted_at = {}

    def update(self, now, running, recording_in_recap=False, ignored=()):
        """`running`: {app_id: name} using the mic now. Returns [(app_id, name)]
        to alert about."""
        for app_id in list(self.active_since):
            if app_id not in running and now - self.last_seen.get(app_id, 0) > GAP_GRACE_SECONDS:
                del self.active_since[app_id]
        to_alert = []
        for app_id, name in running.items():
            self.last_seen[app_id] = now
            self.active_since.setdefault(app_id, now)
            if recording_in_recap or _is_ignored(app_id, name, ignored):
                continue
            if now - self.active_since[app_id] < SUSTAINED_SECONDS:
                continue
            if now - self.alerted_at.get(app_id, -COOLDOWN_SECONDS) < COOLDOWN_SECONDS:
                continue
            self.alerted_at[app_id] = now
            to_alert.append((app_id, name))
        return to_alert


_tracker = MeetingTracker()


def _check_once():
    own = _own_bundle_identifier()
    running = {}
    recording_in_recap = False
    for pid in _process_ids():
        if not _is_running_input(pid):
            continue
        bundle_id = _bundle_id_for(pid)
        if not bundle_id:
            continue
        # Recap's own recording shows up here too (WKWebView's getUserMedia
        # capture is attributed to the host app's own process, same as how
        # mic permission itself is tied to Recap's bundle identity). While
        # Recap is already recording there is nothing to offer, so anything
        # else using the mic is not worth an alert either.
        if bundle_id == own:
            recording_in_recap = True
            continue
        app_id = base_app_id(bundle_id)
        if app_id == base_app_id(own) or is_system_noise(app_id):
            continue
        running.setdefault(app_id, None)

    for app_id in running:
        running[app_id] = friendly_name(app_id)
    ignored = [x.strip().lower() for x in read_config().get("DETECT_IGNORED_APPS", "").split(",") if x.strip()]

    for _app_id, name in _tracker.update(time.monotonic(), running, recording_in_recap, ignored):
        _notify_meeting_detected(name)


def _poll():
    global _poll_timer
    try:
        _check_once()
    except Exception:
        pass
    if read_config().get("DETECT_MEETINGS", "") != "false":
        _poll_timer = threading.Timer(POLL_INTERVAL_SECONDS, _poll)
        _poll_timer.daemon = True
        _poll_timer.start()
    else:
        _poll_timer = None


def sync(window=None):
    """Start/stop polling to match the current DETECT_MEETINGS setting.
    Safe to call any time — at launch (with the real `window`, stored so
    the notification's Start Recording action can reach it later), or with
    no arguments live from a settings save."""
    global _window, _poll_timer
    if window is not None:
        _window = window

    enabled = read_config().get("DETECT_MEETINGS", "") != "false"
    if enabled and _poll_timer is None:
        _poll()
    elif not enabled and _poll_timer is not None:
        _poll_timer.cancel()
        _poll_timer = None


def is_enabled():
    return _poll_timer is not None
