"""Background check: pull random photos from Immich, skip any with hidden people or labels, and have the vision
model clear the rest. Only cleared photos can ever be shown. Run by a timer, a batch at a time."""
import fcntl, random, signal, sys, time
from core import EXTRA_PROMPT, EXTRA_SCHEMA, count, extra_version, Immich, Saved, Store, STATE, Vision, api_key, check_version, config, private_text, read_here, verdict, why_not, ImmichError


def pause(error, drops):
    """Wait out a short network drop. A photo missed this way is simply picked again some other time."""
    if error.status in (401, 403) or drops >= 5:
        raise error
    time.sleep(20)
    return drops + 1


def leaning(cfg):
    """Which photos to look through next: mostly recent ones and ones with people, but some of everything."""
    days = random.choices((90, 365, None), (45, 30, 25))[0] if cfg["favor_recent_days"] > 0 else None
    return {"days": days, "people": cfg["favor_people"] > 1 and random.random() < 0.7}


def run(minutes=25, limit=None, log=print):
    cfg, st = config(), Store()
    lock = open(STATE / "screen.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("already running")
        return 0
    ver, saved = check_version(cfg), Saved()
    saved.tidy(st, cfg, ver)            # before anything that needs a connection
    im = Immich(cfg["immich_url"], api_key())
    try:
        st.send_pending(im)
    except ImmichError as e:
        log(f"Labels still waiting to be saved: {e}")
    hidden = [p["id"] for p in im.people() if p["isHidden"] or p["id"] in st.hiding()]
    tags = [t["id"] for t in im.label_tags()]
    log(f"{len(hidden)} hidden people; {st.cleared(ver)} photos cleared so far")
    if cfg["offline_photos"] > 0:
        try:
            log(f"{saved.refresh(im, st, cfg, ver, hidden)} photos kept here for when Immich can't be reached")
        except ImmichError as e:
            log(f"Photos kept here weren't all refreshed: {e}")
    end, done, empty = time.monotonic() + minutes * 60, 0, 0
    if st.cleared(ver) >= cfg["pool_target"] and not st.without_extras(ver, extra_version(cfg)):
        return 0
    counts, drops, again = {}, 0, st.stale(ver)
    extras = extra_version(cfg)
    with Vision(cfg) as vision:
        # Photos cleared before the screenshot and pet questions were added are asked those first
        for aid in st.without_extras(ver, extras):
            if time.monotonic() > end or (limit is not None and done >= limit):
                break
            try:
                jpeg = im.preview(aid)
                drops = 0
            except ImmichError as e:
                if e.status in (400, 404):              # gone from Immich: it won't be shown anyway
                    st.set_extras(aid, extras, True, 0)
                    continue
                drops = pause(e, drops)
                continue
            try:
                answer = vision.ask(jpeg, prompt=EXTRA_PROMPT, schema=EXTRA_SCHEMA)
            except ValueError:
                answer = {}
            shot = answer.get("screenshot") != "no"
            st.set_extras(aid, extras, shot, count(answer, "pets"))
            key = "screenshot" if shot else "has pets" if count(answer, "pets") else "no pets"
            counts[key] = counts.get(key, 0) + 1
            done += 1
        while time.monotonic() < end and (limit is None or done < limit) and empty < 15:
            new = 0
            try:
                batch, again = again[:12], again[12:]
                batch = batch or im.random_photos(12, hidden, tags, **leaning(cfg))
            except ImmichError as e:
                batch, drops = [], pause(e, drops)
                continue
            for a in batch:
                if time.monotonic() > end or (limit is not None and done >= limit):
                    break
                if st.is_blocked(a["id"]) or st.is_checked(a["id"], a.get("thumbhash"), ver):
                    continue
                try:
                    asset, faces = im.asset(a["id"]), im.faces(a["id"])
                    why = why_not(asset, faces, cfg) or private_text(im.text(a["id"]))
                    jpeg = None if why else im.preview(a["id"])
                    drops = 0
                except ImmichError as e:
                    drops = pause(e, drops)
                    continue
                # Immich's reasons can change (a person unhidden, a face matched), so they aren't recorded
                if not why:
                    words = read_here(jpeg)
                    why = "text couldn't be read" if words is None else private_text(words)
                if not why and st.near_flagged(asset, cfg["near_minutes"]):
                    why = "near a flagged photo"
                if why:
                    counts[why] = counts.get(why, 0) + 1
                    continue
                try:
                    answer = vision.ask(jpeg)
                    ok, reason = verdict(answer)
                except ValueError:
                    answer, ok, reason = {}, False, "unreadable answer"
                people = count(answer, "people")
                if ok and people and not faces:         # someone Immich couldn't recognise, maybe somebody hidden
                    ok, reason = False, why_not(asset, faces, cfg, people)
                st.record(asset, ver, ok, reason, people, count(answer, "pets"), extras)
                counts[reason or "cleared"] = counts.get(reason or "cleared", 0) + 1
                done += 1
                new += 1
            empty = 0 if new else empty + 1
            if st.cleared(ver) >= cfg["pool_target"]:
                break
    log(f"checked {done}: " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items(), key=lambda x: -x[1])))
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))      # so the SSH tunnel is closed too
    try:
        sys.exit(run(limit=int(sys.argv[1]) if len(sys.argv) > 1 else None))
    except (ImmichError, OSError) as e:
        print(f"Stopped: {e}", file=sys.stderr)
        sys.exit(1)
