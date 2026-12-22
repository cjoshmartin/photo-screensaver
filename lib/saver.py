"""The photo screensaver window: cleared photos from Immich on every display, with keys to label what's showing.

R reports a photo (asking which, when two or three are side by side) and what's wrong with it, U undoes, Left/Right previous/next. Anything else closes it.
Labels are saved to Immich. Exit code 3 means there was nothing that could safely be shown.
"""
import collections, json, os, queue, signal, socket, subprocess, sys, threading, time
from pathlib import Path
import gi
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GLib, GLibUnix, Graphene, Gsk, Gtk, Gtk4LayerShell as Layer  # noqa: E402
from core import (HOME, LABELS, RUNTIME, Immich, ImmichError, Saved, Store, api_key, check_version, fresh,  # noqa: E402
                  config)

CSS = """
window { background: black; }
.hint { color: rgba(255,255,255,.75); font-size: 15px; padding: 8px 16px; background: rgba(0,0,0,.45); border-radius: 10px; }
.names { color: white; font-size: 22px; padding: 8px 18px; background: rgba(0,0,0,.45); border-radius: 10px; }
.clock { color: white; font-size: 40px; padding: 6px 20px; background: rgba(0,0,0,.45); border-radius: 10px; }
.panel { background: rgba(15,15,18,.94); color: white; border-radius: 16px; padding: 26px; }
.panel label { font-size: 20px; }
.panel .title { font-size: 26px; font-weight: bold; }
.panel entry { font-size: 22px; }
.chosen { background: rgba(255,255,255,.2); border-radius: 8px; }
"""
REPORT = [("n", "Nudity"), ("s", "Smoking"), ("m", "Middle finger"),
          ("d", "ID, personal document or bank card"), ("p", "A person: wrong name, or hide them")]
KEYS = {"n": "nudity", "s": "smoking", "m": "middle_finger", "d": "private"}
HINT = "R  report     ←  back     any other key closes"
SIDES = {2: ("Left", "Right"), 3: ("Left", "Middle", "Right")}
MOST_CROP = 0.4         # fill the space when no more than this much of a photo's width or height is cut off
GAP = 6                 # pixels between photos side by side


def size_of(jpeg):
    """Width and height, read from a JPEG's header without decoding it."""
    i = 2
    while jpeg[:2] == b"\xff\xd8" and i + 9 < len(jpeg):
        if jpeg[i] != 0xFF:
            i += 1
            continue
        m = jpeg[i + 1]
        if m == 0xFF:
            i += 1
        elif m in (0x01, 0xD8) or 0xD0 <= m <= 0xD7:
            i += 2
        elif 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(jpeg[i + 7:i + 9], "big"), int.from_bytes(jpeg[i + 5:i + 7], "big")
        else:
            i += 2 + int.from_bytes(jpeg[i + 2:i + 4], "big")
    t = Gdk.Texture.new_from_bytes(GLib.Bytes.new(jpeg))       # not a JPEG
    return t.get_width(), t.get_height()


def cut(a, space):
    """How much of a photo shaped a (width / height) is lost filling a space of that shape."""
    return 1 - min(a, space) / max(a, space)


def columns(size, screen):
    """How many photos like this one fill the screen best side by side: 1 for landscape, 2 or 3 for portrait."""
    a = size[0] / size[1]
    return min((1, 2, 3), key=lambda n: cut(a, screen / n) + n * 1e-6)


def cell(i, n, w, h):
    """Where the i-th of n photos side by side goes: x, y, width, height."""
    gap = GAP if n > 1 else 0
    cw = (w - gap * (n - 1)) / n
    return i * (cw + gap), 0, cw, h


def crop(size, faces, space):
    """The part of the photo to show in a space of that shape (x, y, w, h), kept on the faces. All of it if filling
    the space would cut off too much."""
    tw, th = size
    a = tw / th
    if cut(a, space) > MOST_CROP:
        return 0, 0, tw, th
    boxes = [(f["boundingBoxX1"] * tw / f["imageWidth"], f["boundingBoxY1"] * th / f["imageHeight"],
              f["boundingBoxX2"] * tw / f["imageWidth"], f["boundingBoxY2"] * th / f["imageHeight"])
             for f in faces if f.get("imageWidth") and f.get("imageHeight")]
    if a > space:                                   # wider than the space: cut the sides
        w = th * space
        mid = (min(b[0] for b in boxes) + max(b[2] for b in boxes)) / 2 if boxes else tw / 2
        return max(0, min(tw - w, mid - w / 2)), 0, w, th
    h = tw / space                                  # taller: cut top and bottom, keeping a little more of the top
    mid = (min(b[1] for b in boxes) + max(b[3] for b in boxes)) / 2 if boxes else th * 0.42
    return 0, max(0, min(th - h, mid - h / 2)), tw, h


def fit(size, faces, box):
    """Where to draw the whole photo (x, y, scale) so the part chosen by crop fills the box, centred."""
    bx, by, bw, bh = box
    x, y, w, h = crop(size, faces, bw / bh)
    k = min(bw / w, bh / h)
    return bx + (bw - w * k) / 2 - x * k, by + (bh - h * k) / 2 - y * k, k


class Grouper:
    """Puts photos into slides: landscape ones alone, portrait ones two or three side by side.
    A portrait photo waits for company for at most two slides, then shows with what there is."""

    def __init__(self):
        self.held, self.waited = [], 0

    def add(self, p):
        if p["cols"] == 1:
            out = [self.flush_one()] if self.held and self.waited >= 2 else []
            self.waited += bool(self.held)
            return out + [[p]]
        self.held.append(p)                         # the first one waiting decides how many go side by side
        return [self.flush_one()] if len(self.held) >= self.held[0]["cols"] else []

    def flush_one(self):
        group, self.held = self.held[:self.held[0]["cols"]], self.held[self.held[0]["cols"]:]
        self.waited = 0
        return group

    def flush(self):
        out = []
        while self.held:
            out.append(self.flush_one())
        return out


class Slide(Gtk.Widget):
    """One to three photos side by side, each filling its part of the screen."""

    def __init__(self):
        super().__init__(hexpand=True, vexpand=True)
        self.items = []

    def show(self, items):
        self.items = items
        self.queue_draw()

    def do_snapshot(self, s):
        w, h = self.get_width(), self.get_height()
        for i, (tex, faces) in enumerate(self.items):
            box = cell(i, len(self.items), w, h)
            size = tex.get_width(), tex.get_height()
            x, y, k = fit(size, faces, box)
            s.push_clip(Graphene.Rect().init(*box))
            s.append_scaled_texture(tex, Gsk.ScalingFilter.TRILINEAR, Graphene.Rect().init(x, y, size[0] * k, size[1] * k))
            s.pop()


def who_is_in(faces):
    """"Ana, Ben and 1 other", left to right. Empty when Immich found nobody."""
    names, others = [], 0
    for f in sorted(faces, key=lambda f: f["boundingBoxX1"]):
        name = (f.get("person") or {}).get("name")
        if not name:
            others += 1
        elif name not in names:
            names.append(name)
    others += len(names[6:])
    names = names[:6]
    if not names:
        return "" if not others else "1 person, no name yet" if others == 1 else f"{others} people, no names yet"
    if others:
        names.append("1 other" if others == 1 else f"{others} others")
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def taken_at(asset):
    """"Kyoto, Japan", or "Portland, Oregon" in the US. Empty when the photo has no location."""
    e = asset.get("exifInfo") or {}
    country = e.get("country") or ""
    if country.startswith("United States"):
        parts = [e.get("city"), e.get("state") or country]
    else:
        parts = [e.get("city") or e.get("state"), country]
    return ", ".join(dict.fromkeys(p for p in parts if p))


def session_locked():
    return "HYPRLAND_INSTANCE_SIGNATURE" in os.environ and \
        subprocess.run(["omarchy-hyprland-session-locked"], capture_output=True).returncode == 0


def on_battery():
    mains = [p for p in Path("/sys/class/power_supply").glob("*/online") if (p.parent / "type").read_text().strip() == "Mains"]
    return bool(mains) and not any(p.read_text().strip() == "1" for p in mains)


def display(on):
    """Turn the display on if it's off, or off."""
    try:
        lit = [m["dpmsStatus"] for m in json.loads(subprocess.run(["hyprctl", "-j", "monitors"], capture_output=True).stdout)]
    except ValueError:
        return
    if lit and (not all(lit) if on else any(lit)):
        subprocess.run(["omarchy-brightness-display", "on" if on else "off"], capture_output=True)


class Voice:
    """Speaks through the Speak Selection voice, if it's installed. Never holds anything up."""

    def __init__(self, on):
        self.on, self.proc = on, None

    def say(self, text):
        if "PHOTO_SAVER_DEBUG" in os.environ:
            print("say:", text, flush=True)
        if self.on:
            threading.Thread(target=self._say, args=(text,), daemon=True).start()

    def _say(self, text):
        try:
            s = {"voice": "en_US-lessac-medium", "speed": 1.0}
            f = HOME / ".config/speak-selection/settings.json"
            if f.exists():
                s.update(json.loads(f.read_text()))
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.settimeout(20)
            c.connect(str(RUNTIME / "speak-selection-voice.sock"))
            c.sendall((json.dumps({"model": str(HOME / f".local/share/piper-voices/{s['voice']}.onnx"),
                                   "length_scale": 1 / float(s["speed"]), "text": text}) + "\n").encode())
            r = c.makefile("rb")
            head = r.readline().split()
            if not head or head[0] != b"RATE":
                return
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()               # the newest message wins
            p = self.proc = subprocess.Popen(["pw-cat", "--playback", "--raw", "--rate", head[1].decode(), "--channels",
                                              "1", "--format", "s16", "-"], stdin=subprocess.PIPE)
            try:
                while chunk := r.read1(65536):
                    p.stdin.write(chunk)
            finally:
                try:
                    p.stdin.close()
                except OSError:
                    pass                            # cut off by a newer message
                p.wait()
        except (OSError, ValueError):
            pass


class Feed(threading.Thread):
    """Keeps a couple of photos ready. Each is re-checked with Immich as it's fetched. While Immich can't be
    reached, they come from the ones saved on this computer instead."""

    ASK_AGAIN = 60          # seconds between looking whether Immich is back

    def __init__(self, im, cfg, past=False):
        super().__init__(daemon=True)
        self.past = [] if past else None        # with "last": the photos shown most recently
        self.past_done = not past
        self.im, self.cfg, self.ready, self.error = im, cfg, queue.Queue(maxsize=3), None
        self.saved, self.version, self.offline, self.asked = Saved(), check_version(cfg), False, 0

    def check(self, st, aid, thumbhash, people):
        """The photo if it may be shown right now, else None."""
        return fresh(self.im, st, self.cfg, aid, thumbhash, people)

    def recheck(self, st, p):
        """Once more, as it's about to show. Offline, only what's known here can be asked."""
        a = p["asset"]
        if not self.offline:
            try:
                now = self.check(st, a["id"], a.get("thumbhash"), p["people"])
                return now and {**now, "jpeg": p["jpeg"]}
            except ImmichError as e:
                if not e.unreachable:
                    raise
                self.offline = True
        return p if Saved.allowed({**p, "asset": {"people": [], **a}, "version": self.version}, st, self.cfg, self.version) else None

    def look(self, st):
        """Is Immich there? Asked at the start, and every minute while it isn't."""
        self.asked = time.monotonic()
        self.offline = not self.im.there()
        if not self.offline:
            try:
                st.send_pending(self.im)
            except ImmichError as e:
                print("Labels still waiting to be saved:", e, file=sys.stderr)

    def run(self):
        st = Store()
        self.look(st)
        if self.past is not None:
            try:
                self.last(st)
            except ImmichError as e:
                self.offline = self.offline or e.unreachable
                if self.offline:
                    self.last(st)
                else:
                    self.error = str(e)
            self.past_done = True
        misses = 0
        while True:
            if self.offline and time.monotonic() - self.asked > self.ASK_AGAIN:
                self.look(st)
            try:
                was = self.offline
                got = self.from_saved(st) if was else self.from_immich(st)
                if self.offline != was:
                    continue
                misses = 0 if got else misses + 1
                if misses >= (1 if self.offline else 3):
                    raise ImmichError("Immich can't be reached, and no photos are saved here" if self.offline
                                      else "no cleared photos to show")
            except ImmichError as e:
                if e.unreachable:
                    self.offline, self.asked = True, time.monotonic()
                    continue
                self.error = str(e)
                time.sleep(5)

    def last(self, st):
        self.past = []
        here = {p["asset"]["id"]: p for p in self.saved.pick(st, self.cfg, self.version)} if self.offline else {}
        for aid, thumbhash, people in st.last_shown(self.version, 9):
            if self.offline:
                photo = here.get(aid) and self.saved.load(here[aid])
            else:
                photo = self.check(st, aid, thumbhash, people)
                photo = photo and {**photo, "jpeg": self.im.preview(aid)}
            if photo:
                self.past.append(photo)

    def from_immich(self, st):
        got = 0
        for aid, thumbhash, people in st.pick(self.version, self.cfg):
            if self.offline:
                break
            photo = self.check(st, aid, thumbhash, people)
            if photo:
                self.ready.put({**photo, "jpeg": self.im.preview(aid)})
                got += 1
        return got

    def from_saved(self, st):
        got = 0
        for p in self.saved.pick(st, self.cfg, self.version):
            if not self.offline or time.monotonic() - self.asked > self.ASK_AGAIN:
                break
            photo = self.saved.load(p)
            if photo:
                self.ready.put(photo)
                got += 1
        return got or not self.offline or time.monotonic() - self.asked > self.ASK_AGAIN


class Saver(Gtk.Application):
    def __init__(self, cfg, past=False):
        super().__init__(application_id=None)
        self.cfg, self.im, self.st = cfg, Immich(cfg["immich_url"], api_key()), Store()
        self.voice, self.feed = Voice(cfg["speak"]), Feed(self.im, cfg, past)
        self.locked, self.locked_at = session_locked(), time.monotonic()
        self.wins, self.history, self.pos, self.undo = [], [], -1, []
        self.mode, self.pointer, self.last_key, self.started, self.code = "show", None, 0, time.monotonic(), 0
        self.hidden = self.st.hiding()      # people hidden while this is running, or not yet saved
        self.people, self.sending, self.loading = [], threading.Lock(), False
        self.chosen, self.grouper, self.coming, self.aspect = None, Grouper(), collections.deque(), 16 / 9

    @property
    def slide(self):
        """The photos up now, less any flagged since."""
        return self.visible(self.pos)

    def visible(self, i):
        return [p for p in self.history[i] if not self.barred(p)] if 0 <= i < len(self.history) else []

    def spoiled(self):
        """Is a photo up that has since been flagged, or nothing at all?"""
        return not self.slide or len(self.slide) < len(self.history[self.pos])

    @property
    def photo(self):
        """The photo being reported: the one picked, or the only one up."""
        s = self.slide
        return self.chosen if self.chosen is not None else s[0] if len(s) == 1 else None

    # ----- windows -----
    def do_activate(self):
        if self.locked and self.locked_minutes() <= 0:
            return                                  # set never to show over the lock screen
        # Wait for a first photo before covering the screen, so there is never an empty one
        self.feed.start()
        self.hold()
        GLib.timeout_add(100, self.wait_first)
        GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, self.user_active)
        GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self.close)

    def wait_first(self):
        if self.feed.past_done and (self.feed.past or not self.feed.ready.empty()):
            self.build()
            if self.feed.past:
                g = Grouper()
                for p in self.feed.past:
                    self.measure(p)
                self.history = [s for p in self.feed.past for s in g.add(p)] + g.flush()
                self.pos = len(self.history) - 1
                self.draw(self.slide)
                self.schedule()
            else:
                self.step(1)
            return False
        if self.feed.error or time.monotonic() - self.started > 20:
            print("Nothing to show:", self.feed.error or "Immich is too slow", file=sys.stderr, flush=True)
            self.code = 3
            self.quit()
            return False
        return True

    def build(self):
        css = Gtk.CssProvider()
        css.load_from_data(CSS, -1)
        display = Gdk.Display.get_default()
        Gtk.StyleContext.add_provider_for_display(display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        monitors = display.get_monitors()
        g = monitors.get_item(0).get_geometry()
        self.aspect = g.width / g.height if g.width and g.height else 16 / 9
        for i in range(monitors.get_n_items()):
            w = Gtk.ApplicationWindow(application=self, title="Photo screensaver")
            w.set_cursor(Gdk.Cursor.new_from_name("none"))
            Layer.init_for_window(w)
            Layer.set_namespace(w, "photo-screensaver")
            Layer.set_layer(w, Layer.Layer.OVERLAY)
            Layer.set_monitor(w, monitors.get_item(i))
            for e in (Layer.Edge.TOP, Layer.Edge.BOTTOM, Layer.Edge.LEFT, Layer.Edge.RIGHT):
                Layer.set_anchor(w, e, True)
            Layer.set_exclusive_zone(w, -1)
            Layer.set_keyboard_mode(w, Layer.KeyboardMode.EXCLUSIVE if i == 0 and not self.locked else Layer.KeyboardMode.NONE)
            over = Gtk.Overlay()
            w.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=900)
            w.pics = [Slide() for _ in range(2)]
            w.turn = 0
            for n, p in enumerate(w.pics):
                w.stack.add_named(p, str(n))
            over.set_child(w.stack)
            w.names = Gtk.Box(homogeneous=True, spacing=GAP, can_target=False)     # one column per photo up
            over.add_overlay(w.names)
            w.clock = Gtk.Label(halign=Gtk.Align.END, valign=Gtk.Align.END, margin_end=24, margin_bottom=14, visible=False)
            w.clock.add_css_class("clock")
            over.add_overlay(w.clock)
            if i == 0:
                self.marks = Gtk.DrawingArea(can_target=False)
                self.marks.set_draw_func(self.draw_marks)
                over.add_overlay(self.marks)
                self.hint = Gtk.Label(label=HINT, halign=Gtk.Align.CENTER, valign=Gtk.Align.END, margin_bottom=14)
                self.hint.add_css_class("hint")
                self.hint.set_visible(not self.locked)
                over.add_overlay(self.hint)
                self.panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.END,
                                     valign=Gtk.Align.CENTER, margin_end=40, width_request=520, visible=False)
                self.panel.add_css_class("panel")
                over.add_overlay(self.panel)
            w.set_child(over)
            k = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
            k.connect("key-pressed", self.on_key)
            w.add_controller(k)
            m = Gtk.EventControllerMotion()
            m.connect("motion", self.on_motion)
            w.add_controller(m)
            c = Gtk.GestureClick(button=0)
            c.connect("pressed", lambda *_: self.mode == "show" and self.close())
            w.add_controller(c)
            s = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.BOTH_AXES)
            s.connect("scroll", lambda *_: self.mode == "show" and self.close())
            w.add_controller(s)
            w.present()
            self.wins.append(w)
        GLib.timeout_add_seconds(2, self.watch_lock)
        self.show_time()
        GLib.timeout_add_seconds(1, self.show_time)

    def watch_lock(self):
        """Photos carry on over the lock screen (a Hyprland rule draws this window above it, without input)."""
        def ask():
            GLib.idle_add(self.lock_state, session_locked())
        if "HYPRLAND_INSTANCE_SIGNATURE" in os.environ:
            threading.Thread(target=ask, daemon=True).start()
        return True

    def locked_minutes(self):
        return self.cfg["locked_minutes_battery" if on_battery() else "locked_minutes"]

    def lock_state(self, locked):
        if self.locked and not locked:
            return self.close()                     # unlocked: someone is back
        if locked and not self.locked:
            self.locked, self.locked_at = True, time.monotonic()
            for w in self.wins:                     # every key belongs to the lock screen now
                Layer.set_keyboard_mode(w, Layer.KeyboardMode.NONE)
            if self.mode != "show":
                self.end_panel()                    # no names on a locked screen
            self.hint.set_visible(False)
            self.show_names(self.slide)
        if locked:
            over = time.monotonic() - self.locked_at > self.locked_minutes() * 60
            # The lock screen turns the display off five seconds in; undo that, or at the end leave it off
            threading.Thread(target=display, args=(not over,), daemon=False).start()
            if over:
                self.close()
        return False

    # ----- slides -----
    def schedule(self):
        if getattr(self, "timer", 0):
            GLib.source_remove(self.timer)
        # While labelling, look more often whether they've walked away
        wait = self.cfg["slide_seconds"] if self.mode == "show" else min(15, self.cfg["slide_seconds"])
        self.timer = GLib.timeout_add(int(wait * 1000), self.tick)

    def tick(self):
        self.timer = 0
        if self.mode != "show" and time.monotonic() - self.last_key > 60:
            self.end_panel()                        # walked away while labelling: don't leave the photo up
        if self.mode == "show":
            self.step(1)
        else:
            self.schedule()
        return False

    def barred(self, photo):
        """Flagged, or holding someone hidden, since it was fetched."""
        return self.st.is_blocked(photo["asset"]["id"]) or any(
            (f.get("person") or {}).get("id") in self.hidden for f in photo["faces"])

    def step(self, by):
        if by < 0:
            i = self.pos - 1
            while i >= 0 and not self.visible(i):
                i -= 1
            if i >= 0:
                self.pos = i
                self.draw(self.slide)
        else:
            i = self.pos + 1
            while i < len(self.history) and not self.visible(i):
                i += 1
            if i < len(self.history):
                self.pos = i
                self.draw(self.slide)
            else:
                if self.history and self.spoiled():
                    self.draw(None)                 # never leave a flagged photo up while the next one loads
                if not self.loading:
                    self.loading = True
                    threading.Thread(target=self.load_next, daemon=True).start()
        self.schedule()

    def measure(self, p):
        p["size"] = size_of(p["jpeg"])
        p["cols"] = columns(p["size"], self.aspect)
        return p

    def load_next(self):
        """In the background: put the next slide together from the ready photos, asking Immich about each once more
        as it's about to show. A portrait photo waits a few seconds for another to go beside it."""
        try:
            while not self.coming:
                try:
                    p = self.feed.ready.get(timeout=4) if self.grouper.held else self.feed.ready.get_nowait()
                except queue.Empty:
                    if self.grouper.held:
                        self.coming.append(self.grouper.flush_one())
                    break
                p = self.feed.recheck(self.st, p)
                if p:
                    self.coming.extend(self.grouper.add(self.measure(p)))
        except (ImmichError, GLib.Error) as e:
            print("Immich:", e, file=sys.stderr, flush=True)
        GLib.idle_add(self.show_next, self.coming.popleft() if self.coming else [])

    def show_next(self, slide):
        self.loading = False
        slide = [p for p in slide if not self.barred(p)]
        if slide:
            self.history = self.history[-19:] + [slide]
            self.pos = len(self.history) - 1
            if self.mode != "show":
                self.pos -= 1                       # someone is labelling: keep theirs up, this one is next
            else:
                for p in slide:
                    self.st.shown(p["asset"]["id"])
                self.draw(slide)
        elif self.spoiled():
            GLib.timeout_add(1000, lambda: self.mode == "show" and self.step(1))    # the screen is black: try again
        return False

    def draw(self, slide, at_once=False):
        self.chosen, items = None, []
        for p in slide or ():
            try:
                items.append((Gdk.Texture.new_from_bytes(GLib.Bytes.new(p["jpeg"])), p["faces"]))
            except GLib.Error:
                pass
        for w in self.wins:
            w.turn ^= 1
            w.pics[w.turn].show(items)
            w.stack.set_transition_duration(0 if at_once or not items else 900)
            w.stack.set_visible_child_name(str(w.turn))
            if at_once or not items:
                w.pics[w.turn ^ 1].show([])
        self.show_names(slide or [])
        self.marks.queue_draw()

    def caption(self, photo):
        parts = []
        if self.cfg["show_names"] and not self.locked:
            parts.append(who_is_in(photo["faces"]))
        if self.cfg["show_place"]:
            parts.append(taken_at(photo["asset"]))
        return [x for x in parts if x]

    def show_names(self, slide):
        """Who and where, on each photo: the first at the bottom, the next at the top, and so on.
        Names stay off the lock screen."""
        slide = [p for p in slide if not self.barred(p)]
        for w in self.wins:
            while c := w.names.get_first_child():
                w.names.remove(c)
            for i, p in enumerate(slide):
                text = "\n".join(self.caption(p))
                top = i % 2 == 1
                under_clock = not top and i == len(slide) - 1 and len(slide) > 1
                label = Gtk.Label(label=text, visible=bool(text), wrap=True, xalign=0, halign=Gtk.Align.START,
                                  valign=Gtk.Align.START if top else Gtk.Align.END, margin_start=24,
                                  margin_top=14, margin_bottom=100 if under_clock else 14,
                                  max_width_chars=40 if len(slide) == 1 else 28)
                label.add_css_class("names")
                w.names.append(label)

    def show_time(self):
        now = time.strftime(self.cfg["clock_format"])
        for w in self.wins:
            if w.clock.get_label() != now:
                w.clock.set_label(now)
                w.clock.set_visible(bool(now))
        return bool(now)

    def rename(self, aid, face_id, person):
        """Keep the names right on photos already fetched, after a correction (or None to undo it)."""
        for p in (p for s in self.history for p in s):
            for f in p["faces"] if p["asset"]["id"] == aid else ():
                if f["id"] == face_id:
                    if person:
                        f.setdefault("was", f.get("person"))
                        f["person"] = person
                    elif "was" in f:
                        f["person"] = f.pop("was")
        if any(p["asset"]["id"] == aid for p in self.slide):
            self.show_names(self.slide)

    # ----- input -----
    def on_motion(self, _c, x, y):
        if self.pointer is None:
            self.pointer = (x, y)
        elif self.mode == "show" and abs(x - self.pointer[0]) + abs(y - self.pointer[1]) > 12:
            self.close()

    def user_active(self):
        """Input this window never sees, such as a volume key or another screen, also means someone is back."""
        if self.locked:
            self.close()
            return True

        def later():
            if self.mode == "show" and time.monotonic() - self.last_key > 1.5:
                self.close()
            return False
        GLib.timeout_add(400, later)
        return True

    def on_key(self, _c, val, _code, state):
        name = (Gdk.keyval_name(val) or "").lower()
        if name in ("shift_l", "shift_r", "control_l", "control_r", "alt_l", "alt_r", "super_l", "super_r", "caps_lock"):
            return self.mode != "show" or self.close() or True
        self.last_key = time.monotonic()
        if self.mode == "show":
            if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK):
                self.close()
            elif name == "r":
                self.report()
            elif name == "u":
                self.undo_last()
            elif name == "left":
                self.step(-1)
            elif name == "right":
                self.step(1)
            else:
                self.close()
            return True
        return self.panel_key(name, bool(state & Gdk.ModifierType.CONTROL_MASK))

    def close(self, *_):
        if self.sending.acquire(blocking=False):
            self.quit()
        else:                                   # let a label finish saving, but uncover the screen now
            for w in self.wins:
                w.set_visible(False)
            GLib.timeout_add(100, self.close)
        return False

    # ----- labels -----
    def send(self, todo, done=None):
        """Run [(Immich call, args), ...] in the background. What can't be sent is kept and retried."""
        def work():
            with self.sending:
                out, failed = None, None
                for i, (op, args) in enumerate(todo):
                    try:
                        self.st.send_pending(self.im)       # keeps labels in the order they were made
                        out = getattr(self.im, op)(*args)
                        self.st.sent(op, args)
                    except ImmichError as e:
                        failed = str(e)
                        for later in todo[i:]:
                            self.st.queue(later[0], *later[1])
                        break
            if failed:
                print("Immich:", failed, file=sys.stderr, flush=True)
                GLib.idle_add(self.voice.say, "Immich didn't save that. It's blocked here, and I'll try again later.")
            elif done:
                GLib.idle_add(done, out)
        threading.Thread(target=work, daemon=False).start()

    def report(self, which=None):
        """One key opens this; what's wrong with the photo is picked here. With photos side by side, which one first."""
        s = self.slide
        if not s:
            return
        if len(s) > 1 and which is None:
            self.mode, self.pick, self.chosen = "which", 0, None
            self.show_panel("Which photo?", [], "Press its number, or use the arrows and Enter. Escape cancels.")
            self.move_which(0)
            return self.voice.say("Which photo? " + ", ".join(f"{i + 1}, {side}" for i, side in
                                                               enumerate(SIDES[len(s)])) + ". Escape cancels.")
        self.chosen = s[which] if len(s) > 1 else None
        self.mode, self.pick = "report", 0
        self.choices = REPORT + ([("u", "Undo the last report")] if self.undo else [])
        self.show_panel("What's wrong with this photo?", [], "Press a letter, or use the arrows and Enter. Escape cancels.")
        self.move_choice(0)
        self.voice.say("Report this photo. " + " ".join(f"{k.upper()}, {t}." for k, t in self.choices) + " Escape cancels.")

    def move_which(self, by):
        sides = SIDES[len(self.slide)]
        self.pick = (self.pick + by) % len(sides)
        self.fill([f"{i + 1}   {side}" for i, side in enumerate(sides)], self.pick)
        self.panel.queue_resize()
        self.marks.queue_draw()

    def move_choice(self, by):
        self.pick = (self.pick + by) % len(self.choices)
        self.fill([f"{k.upper()}   {t}" for k, t in self.choices], self.pick)
        self.panel.queue_resize()

    def reported(self, key):
        self.end_panel()
        if key == "p":
            self.who()
        elif key == "u":
            self.undo_last()
        else:
            self.flag(KEYS[key])

    def block(self, aid, label):
        self.st.block(aid, label)
        self.feed.saved.drop(aid)

    def flag(self, label):
        if not self.photo:
            return
        a = self.photo["asset"]
        self.block(a["id"], label)               # blocked here first, whatever happens next
        near = self.st.block_near(a, self.cfg["near_minutes"]) if label in ("nudity", "private") else 0
        self.undo.append(("tag", a["id"], label))
        self.drop_saved()
        self.draw(None)
        self.step(1)
        self.send([("add_tag", (a["id"], label))])
        self.voice.say(f"Labelled {LABELS[label].lower()}. Photo removed" +
                       (f", and {near} taken around the same time." if near else "."))

    def undo_last(self):
        if not self.undo:
            return self.voice.say("Nothing to undo.")
        kind, aid, *rest = self.undo.pop()
        self.st.unblock(aid)
        if kind == "tag":
            self.send([("remove_tag", (aid, rest[0]))])
        else:
            face, old, hid = rest
            todo = [("assign_face", (face, old))] if old else []
            if not old:
                # Immich can't put a face back to "nobody", so keep the photo out instead
                self.block(aid, "person")
            if hid:
                self.hidden.discard(hid)
                self.st.sent("set_hidden", (hid,))
                todo.append(("set_hidden", (hid, False)))
            self.rename(aid, face, None)
            self.send(todo)
        self.voice.say("Undone.")

    # ----- who is this -----
    def who(self):
        if not self.photo:
            return
        try:
            if self.feed.offline:
                raise ImmichError("Immich can't be reached")
            self.faces = sorted(self.im.faces(self.photo["asset"]["id"]), key=lambda f: f["boundingBoxX1"])[:9]
            self.people = sorted(self.im.people(), key=lambda p: (not p["name"], p["name"].casefold()))
        except ImmichError as e:
            print(e, file=sys.stderr)
            self.block(self.photo["asset"]["id"], "person")
            self.draw(None)
            self.step(1)
            return self.voice.say("Immich can't be reached, so I only removed the photo.")
        if not self.faces:
            a = self.photo["asset"]
            self.block(a["id"], "person")
            self.undo.append(("tag", a["id"], "person"))
            self.draw(None)
            self.step(1)
            self.send([("add_tag", (a["id"], "person"))])
            return self.voice.say("Immich found no face in that photo, so I labelled it and removed it.")
        self.face = None
        if len(self.faces) == 1:
            return self.choose_face(0)
        self.mode = "face"
        self.show_panel("Whose face is wrong?", [f"{i + 1}   {self.face_name(f)}" for i, f in enumerate(self.faces)],
                        "Press its number. Escape cancels.")
        self.voice.say("Which face? From left to right: " +
                       ", ".join(f"{i + 1}, {self.face_name(f)}" for i, f in enumerate(self.faces)))

    @staticmethod
    def face_name(f):
        p = f.get("person")
        return (p["name"] or "no name") if p else "not matched"

    def choose_face(self, i):
        self.face, self.mode, self.pick = self.faces[i], "name", 0
        self.show_panel("Who is this?", [], "Type a name, then Enter. Ctrl+H hides this person from now on. "
                        "Escape cancels.", entry=True)
        self.filter("")
        self.marks.queue_draw()
        self.voice.say(f"{self.face_name(self.face)}. Who is this? Type a name and press Enter, "
                       "or Control H to hide this person.")

    def matches(self, text):
        t = text.strip().casefold()
        named = [p for p in self.people if p["name"]]
        hit = [p for p in named if t and t in p["name"].casefold()]
        hit.sort(key=lambda p: (p["name"].casefold() != t, not p["name"].casefold().startswith(t)))
        rows = [("person", p) for p in hit[:6]]
        if t and not any(p["name"].casefold() == t for p in hit):
            rows.append(("new", text.strip()))
        return rows

    def filter(self, text):
        self.rows = self.matches(text)
        self.pick = min(self.pick, max(0, len(self.rows) - 1))
        self.fill([(r["name"] + ("   (hidden)" if r["isHidden"] else "")) if k == "person" else f"New person: {r}"
                   for k, r in self.rows], self.pick)

    def panel_key(self, name, ctrl):
        if name == "escape":
            self.end_panel()
            self.voice.say("Cancelled.")
            return True
        if self.mode == "which":
            n = len(self.slide)
            if name in ("down", "up", "left", "right"):
                self.move_which(1 if name in ("down", "right") else -1)
                self.voice.say(SIDES[n][self.pick])
            elif name in ("return", "kp_enter"):
                self.report(self.pick)
            elif name[-1:].isdigit() and 1 <= int(name[-1]) <= n:
                self.report(int(name[-1]) - 1)
            return True
        if self.mode == "report":
            if name in ("down", "up"):
                self.move_choice(1 if name == "down" else -1)
                self.voice.say(self.choices[self.pick][1])
            elif name in ("return", "kp_enter"):
                self.reported(self.choices[self.pick][0])
            elif name in [k for k, _ in self.choices]:
                self.reported(name)
            return True
        if self.mode == "face":
            if name[-1:].isdigit() and 1 <= int(name[-1]) <= len(self.faces):
                self.choose_face(int(name[-1]) - 1)
            return True
        if self.mode == "name":
            if ctrl and name == "h":
                self.hide_person()
            elif name in ("down", "up") and self.rows:
                self.pick = (self.pick + (1 if name == "down" else -1)) % len(self.rows)
                self.filter(self.entry.get_text())
                self.voice.say(self.row_text(self.pick))
            elif name in ("return", "kp_enter"):
                if self.rows:
                    self.assign(*self.rows[self.pick])
            else:
                return False                        # ordinary typing goes to the box
            return True
        if self.mode == "hide?":
            if name == "y":
                self.finish_assign(True)
            elif name in ("n", "return", "kp_enter"):
                self.finish_assign(False)
            return True
        return True

    def row_text(self, i):
        k, r = self.rows[i]
        return f"New person, {r}" if k == "new" else r["name"] + (", hidden" if r["isHidden"] else "")

    def assign(self, kind, who):
        if kind == "person" and who["isHidden"]:
            self.target = who
            return self.finish_assign(False)
        self.target = who if kind == "person" else {"id": None, "name": who, "isHidden": False}
        self.mode = "hide?"
        self.show_panel(f"Hide {self.target['name']}?", ["Y   Hide them from now on", "N   Just fix the name"], "")
        self.voice.say(f"Hide {self.target['name']} from now on? Y or N.")

    def finish_assign(self, hide):
        a, t, face = self.photo["asset"], self.target, self.face
        old = (face.get("person") or {}).get("id")
        gone = hide or t["isHidden"]
        if gone:
            self.block(a["id"], "person")
            if hide and t["id"]:
                self.hide_here(t["id"])
        self.end_panel()
        self.rename(a["id"], face["id"], t)
        if gone:
            self.draw(None)
            self.step(1)
        if t["id"]:
            self.undo.append(("face", a["id"], face["id"], old, t["id"] if hide else None))
            self.send(([("set_hidden", (t["id"], True))] if hide else []) + [("assign_face", (face["id"], t["id"]))])
        else:
            self.send([("new_person_for_face", (t["name"], hide, face["id"]))],
                      lambda pid: (t.update(id=pid), self.undo.append(("face", a["id"], face["id"], old, pid if hide else None)))[1])
        self.voice.say(f"Labelled {t['name']}." + (" Photo removed." if gone else "") +
                       (" They won't be shown again." if hide else ""))

    def hide_person(self):
        """Hide whoever Immich thinks this is, everywhere."""
        face = self.face
        p = face.get("person")
        a = self.photo["asset"]
        self.block(a["id"], "person")
        if p:
            self.hide_here(p["id"])
        self.end_panel()
        self.draw(None)
        self.step(1)
        if p:
            self.undo.append(("face", a["id"], face["id"], p["id"], p["id"]))
            self.send([("set_hidden", (p["id"], True))])
            self.voice.say(f"{p['name'] or 'This person'} is now hidden. Photo removed.")
        else:
            self.undo.append(("tag", a["id"], "person"))
            self.send([("add_tag", (a["id"], "person"))])
            self.voice.say("Immich hasn't matched this face, so I labelled the photo and removed it.")

    def hide_here(self, person_id):
        """Applies at once, also to photos already fetched, and survives Immich being unreachable."""
        self.hidden.add(person_id)
        self.st.hide(person_id)
        self.drop_saved()

    def drop_saved(self):
        """Take what was just reported off this computer too."""
        self.feed.saved.tidy(self.st, self.cfg, self.feed.version, self.hidden)

    # ----- panel -----
    def show_panel(self, title, rows, foot, entry=False):
        while c := self.panel.get_first_child():
            self.panel.remove(c)
        t = Gtk.Label(label=title, xalign=0, wrap=True)
        t.add_css_class("title")
        self.panel.append(t)
        if entry:
            self.entry = Gtk.Entry()
            self.entry.update_property([Gtk.AccessibleProperty.LABEL], [title])
            self.entry.connect("changed", lambda e: (setattr(self, "pick", 0), self.filter(e.get_text())))
            self.panel.append(self.entry)
        self.list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.panel.append(self.list)
        self.fill(rows)
        s = self.slide
        right = self.photo is not None and len(s) > 1 and any(p is self.photo for p in s[len(s) // 2 + len(s) % 2:])
        self.panel.set_halign(Gtk.Align.START if right else Gtk.Align.END)
        self.panel.set_margin_start(40 if right else 0)
        if foot:
            self.panel.append(Gtk.Label(label=foot, xalign=0, wrap=True, max_width_chars=44))
        self.panel.set_visible(True)
        self.hint.set_visible(False)
        self.marks.queue_draw()
        if entry:
            self.entry.grab_focus()

    def fill(self, rows, chosen=None):
        while c := self.list.get_first_child():
            self.list.remove(c)
        for i, r in enumerate(rows):
            l = Gtk.Label(label=r, xalign=0)
            if i == chosen:
                l.add_css_class("chosen")
            self.list.append(l)

    def end_panel(self):
        self.mode, self.face = "show", None
        self.panel.set_visible(False)
        self.hint.set_visible(not self.locked)
        self.marks.queue_draw()
        self.schedule()

    def draw_marks(self, _area, cr, w, h):
        """Number the photos while asking which, and the faces while asking whose."""
        s = self.slide
        if self.mode == "which":
            for i in range(len(s)):
                x, y, cw, ch = cell(i, len(s), w, h)
                if i == self.pick:
                    cr.set_source_rgba(1, .85, .2, 1)
                    cr.set_line_width(8)
                    cr.rectangle(x + 4, y + 4, cw - 8, ch - 8)
                    cr.stroke()
                cr.set_source_rgba(0, 0, 0, .55)
                cr.arc(x + cw / 2, 90, 46, 0, 6.2832)
                cr.fill()
                cr.set_source_rgba(1, .85, .2, 1 if i == self.pick else .7)
                cr.set_font_size(56)
                ext = cr.text_extents(str(i + 1))
                cr.move_to(x + cw / 2 - ext.width / 2 - ext.x_bearing, 90 + ext.height / 2)
                cr.show_text(str(i + 1))
            return
        photo = self.photo
        if self.mode not in ("face", "name") or photo is None or not any(p is photo for p in s):
            return
        box = cell([i for i, p in enumerate(s) if p is photo][0], len(s), w, h)
        size = photo.get("size") or size_of(photo["jpeg"])
        ox, oy, k = fit(size, photo["faces"], box)
        cr.rectangle(*box)
        cr.clip()
        for i, f in enumerate(self.faces):
            if not f.get("imageWidth") or not f.get("imageHeight"):
                continue
            sx, sy = size[0] / f["imageWidth"] * k, size[1] / f["imageHeight"] * k
            on = self.face is None or f is self.face
            x, y = ox + f["boundingBoxX1"] * sx, oy + f["boundingBoxY1"] * sy
            cr.set_source_rgba(1, .85, .2, 1 if on else .25)
            cr.set_line_width(4)
            cr.rectangle(x, y, (f["boundingBoxX2"] - f["boundingBoxX1"]) * sx, (f["boundingBoxY2"] - f["boundingBoxY1"]) * sy)
            cr.stroke()
            cr.set_font_size(34)
            cr.move_to(x + 4, max(box[1] + 34, y - 8))
            cr.show_text(str(i + 1))

def main():
    os.environ.pop("LD_PRELOAD", None)      # only this window needs it, not what it starts
    try:
        app = Saver(config(), "last" in sys.argv[1:])
    except ImmichError as e:
        print("Nothing to show:", e, file=sys.stderr)
        return 3
    app.run([])
    return app.code


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.exit(code)
