"""The photo screensaver window: cleared photos from Immich on every display, with keys to label what's showing.

R reports a photo and asks what's wrong with it, U undoes, Left/Right previous/next. Anything else closes it.
Labels are saved to Immich. Exit code 3 means there was nothing that could safely be shown.
"""
import json, os, queue, signal, socket, subprocess, sys, threading, time
from pathlib import Path
import gi
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GLib, GLibUnix, Gtk, Gtk4LayerShell as Layer  # noqa: E402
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
        self.im, self.cfg, self.ready, self.error = im, cfg, queue.Queue(maxsize=2), None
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
        for aid, thumbhash, people in st.last_shown(self.version):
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

    @property
    def photo(self):
        return self.history[self.pos] if 0 <= self.pos < len(self.history) else None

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
                self.history, self.pos = list(self.feed.past), len(self.feed.past) - 1
                self.draw(self.photo)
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
            w.pics = [Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN) for _ in range(2)]
            w.turn = 0
            for n, p in enumerate(w.pics):
                w.stack.add_named(p, str(n))
            over.set_child(w.stack)
            w.names = Gtk.Label(halign=Gtk.Align.START, valign=Gtk.Align.END, margin_start=24, margin_bottom=14,
                                wrap=True, xalign=0, max_width_chars=40, visible=False)
            w.names.add_css_class("names")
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
            self.show_names(self.photo)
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
            while i >= 0 and self.barred(self.history[i]):
                i -= 1
            if i >= 0:
                self.pos = i
                self.draw(self.photo)
        else:
            i = self.pos + 1
            while i < len(self.history) and self.barred(self.history[i]):
                i += 1
            if i < len(self.history):
                self.pos = i
                self.draw(self.photo)
            else:
                if self.photo and self.barred(self.photo):
                    self.draw(None)                 # never leave a flagged photo up while the next one loads
                if not self.loading:
                    self.loading = True
                    threading.Thread(target=self.load_next, daemon=True).start()
        self.schedule()

    def load_next(self):
        """In the background: take the next ready photo, asking Immich about it once more as it's about to show."""
        photo = None
        while photo is None:
            try:
                p = self.feed.ready.get_nowait()
                photo = self.feed.recheck(self.st, p)
            except queue.Empty:
                break
            except ImmichError as e:
                print("Immich:", e, file=sys.stderr, flush=True)
                break
        GLib.idle_add(self.show_next, photo)

    def show_next(self, photo):
        self.loading = False
        if photo and not self.barred(photo):
            self.history = self.history[-19:] + [photo]
            self.pos = len(self.history) - 1
            if self.mode != "show":
                self.pos -= 1                       # someone is labelling: keep theirs up, this one is next
            else:
                self.st.shown(photo["asset"]["id"])
                self.draw(photo)
        elif not self.photo or self.barred(self.photo):
            GLib.timeout_add(1000, lambda: self.mode == "show" and self.step(1))    # the screen is black: try again
        return False

    def draw(self, photo, at_once=False):
        try:
            tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(photo["jpeg"])) if photo else None
        except GLib.Error:
            tex = None
        for w in self.wins:
            w.turn ^= 1
            w.pics[w.turn].set_paintable(tex)
            w.stack.set_transition_duration(0 if at_once or photo is None else 900)
            w.stack.set_visible_child_name(str(w.turn))
            if at_once or photo is None:
                w.pics[w.turn ^ 1].set_paintable(None)
        self.show_names(photo)
        self.marks.queue_draw()

    def show_names(self, photo):
        """Who and where, in the corner. Names stay off the lock screen."""
        lines = []
        if photo and not self.barred(photo):
            if self.cfg["show_names"] and not self.locked:
                lines.append(who_is_in(photo["faces"]))
            if self.cfg["show_place"]:
                lines.append(taken_at(photo["asset"]))
        text = "\n".join(l for l in lines if l)
        for w in self.wins:
            w.names.set_label(text)
            w.names.set_visible(bool(text))

    def show_time(self):
        now = time.strftime(self.cfg["clock_format"])
        for w in self.wins:
            if w.clock.get_label() != now:
                w.clock.set_label(now)
                w.clock.set_visible(bool(now))
        return bool(now)

    def rename(self, aid, face_id, person):
        """Keep the names right on photos already fetched, after a correction (or None to undo it)."""
        for p in self.history:
            for f in p["faces"] if p["asset"]["id"] == aid else ():
                if f["id"] == face_id:
                    if person:
                        f.setdefault("was", f.get("person"))
                        f["person"] = person
                    elif "was" in f:
                        f["person"] = f.pop("was")
        if self.photo and self.photo["asset"]["id"] == aid and not self.barred(self.photo):
            self.show_names(self.photo)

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

    def report(self):
        """One key opens this; what's wrong with the photo is picked here."""
        if not self.photo:
            return
        self.mode, self.pick = "report", 0
        self.choices = REPORT + ([("u", "Undo the last report")] if self.undo else [])
        self.show_panel("What's wrong with this photo?", [], "Press a letter, or use the arrows and Enter. Escape cancels.")
        self.move_choice(0)
        self.voice.say("Report this photo. " + " ".join(f"{k.upper()}, {t}." for k, t in self.choices) + " Escape cancels.")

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
        """Number the faces while asking about them."""
        if self.mode not in ("face", "name") or not self.photo:
            return
        a = self.faces[0]
        iw, ih = a["imageWidth"], a["imageHeight"]
        if not iw or not ih:
            return
        k = min(w / iw, h / ih)
        ox, oy = (w - iw * k) / 2, (h - ih * k) / 2
        for i, f in enumerate(self.faces):
            on = self.face is None or f is self.face
            x, y = ox + f["boundingBoxX1"] * k, oy + f["boundingBoxY1"] * k
            cr.set_source_rgba(1, .85, .2, 1 if on else .25)
            cr.set_line_width(4)
            cr.rectangle(x, y, (f["boundingBoxX2"] - f["boundingBoxX1"]) * k, (f["boundingBoxY2"] - f["boundingBoxY1"]) * k)
            cr.stroke()
            cr.set_font_size(34)
            cr.move_to(x + 4, max(34, y - 8))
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
