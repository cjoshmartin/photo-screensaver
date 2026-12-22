# Photo Screensaver

A screensaver for Omarchy that shows photos from your own [Immich](https://immich.app) server, and tries to leave out the ones you wouldn't want on a screen.

It leaves out:

- people you've hidden in Immich;
- nudity, smoking and middle fingers;
- IDs, personal documents and bank cards;
- screenshots;
- anything you've reported.

Photos are checked by a vision model in [Ollama](https://ollama.com), on your computer or another one you own. Nothing is sent to an online service. About 100 checked photos are kept on the computer showing them, so it still works when Immich can't be reached.

> **It can miss things.** The vision model is small. In one test on real photos, it caught only half of those with words like "passport" or "debit" in them, which is why there's a separate text check. Its nudity check hasn't been measured on real photos. Don't rely on it where a wrong photo would do harm, and remember that photos also show while the screen is locked.

## Keys

Photos start after 2.5 minutes and change every 30 seconds. Landscape photos fill the screen. Portrait photos are shown two or three side by side, each filling its column, so there are no black bars. The crop is kept on the faces. Photos too wide or too tall to fill the space without losing more than 40% are shown whole. Who is in each photo and where it was taken are shown on the photo, alternating between the bottom and the top when they are side by side.

While photos are showing:

| Press | Does |
|---|---|
| R | Reports a photo. With photos side by side, it first asks which one (1, 2 or 3, or the arrows). Then a menu asks whether it's nudity, smoking, a middle finger, a document or card, or a person to rename or hide |
| U | Undoes the last report |
| Left, Right | Previous and next photo |
| Anything else, or the mouse | Closes the screensaver |

Reports are saved in Immich as tags under `Screensaver/`, and changes to people are made in Immich too. Adding one of those tags yourself also keeps a photo out.

## What you need

- Omarchy 4.6 or later. It was made and tested on 4.6.1 only.
- An Immich server with face recognition on. It was tested with 3.4.2.
- Ollama with a vision model that fits your hardware. The default is `qwen3.5:4b`:
  ```bash
  ollama pull qwen3.5:4b
  ```

## Install or update

1. Get this folder:
   ```bash
   git clone https://github.com/cjoshmartin/photo-screensaver.git ~/Projects/photo-screensaver
   ```
2. Run the installer. If it lists missing packages, install them and run it again:
   ```bash
   ~/Projects/photo-screensaver/install.sh
   ```
3. In `~/.config/photo-screensaver/config.json`, set `immich_url` to your server. If Ollama is on another computer, set `vision_ssh` to `user@host`. You need to be able to sign in to it with an SSH key.
4. In Immich, go to Account Settings > API Keys and make a key with these permissions: `asset.read`, `asset.view`, `person.read`, `person.create`, `person.update`, `face.read`, `face.update`, `tag.read`, `tag.create`, `tag.update` and `tag.asset`.
5. Store the key in your keyring. It asks for it as a password:
   ```bash
   secret-tool store --label="Immich screensaver" service immich-screensaver
   ```
6. Check the first few photos:
   ```bash
   photo-screensaver check 20
   ```
7. Start it:
   ```bash
   photo-screensaver
   ```

After that, more photos are checked in the background every few minutes. Until some are cleared, Omarchy's own screensaver shows instead.

The installer adds one line to `hyprland.lua` and turns off Omarchy's own screensaver timer in `shell.json`. It saves a copy of each first. The lock timer isn't changed.

For menu entries, paste the lines from [`menu.jsonc`](menu.jsonc) into your Omarchy menu file.

To see which installed files differ from this folder, without changing anything:

```bash
./install.sh --check
```

## Commands

| Command | Does |
|---|---|
| `photo-screensaver` | Starts it now |
| `photo-screensaver last` | Goes back to the last few photos shown, to report one |
| `photo-screensaver status` | Says how many photos are cleared, and why others were left out |
| `photo-screensaver check 20` | Checks 20 more photos now |
| `photo-screensaver named-only on` | Leaves out photos with anyone who has no name in Immich. Use `off` to allow them |

To stop it starting by itself, use Omarchy's own switch, `omarchy toggle screensaver`.

## How a photo gets shown

When in doubt, a photo is left out. To be shown, it has to pass all of these:

1. **Immich:** nobody hidden is in it, every face is matched to someone, and it has no `Screensaver/` tag.
2. **Text:** it doesn't have words found on IDs, cards and paperwork, a valid card number, or more than 15 words. The text comes from Immich and from `tesseract` on this computer.
3. **The vision model:** it has to answer a plain "no" to every question. It also counts pets, so photos with them come up more often. "Maybe" counts as yes.
4. **Screenshots:** files named like a screenshot, and PNGs no camera made, are left out. The vision model is asked too.
5. **Faces:** if the model sees people but Immich found no faces, it's left out, because one of them could be someone hidden.

Immich's answers and text are checked again just before each photo is shown, so hiding someone takes effect right away. Reporting nudity or a document also blocks photos taken within 10 minutes of it.

## When Immich can't be reached

If there's no connection, photos come from a small set saved on this computer, and it looks for Immich again every minute. Reports still work: the photo is blocked and deleted here right away, and the tag is sent later. Changing who's in a photo needs a connection.

- **Where they are:** `~/.cache/photo-screensaver`, readable only by your user account. They're ordinary picture files, so they're only as private as your disk. Exact locations aren't saved, only the town.
- **Keeping them right:** the background check asks Immich about each one again about once an hour, and deletes any that may no longer be shown. It swaps them for others after a week.
- **What it can't know:** if you hide someone or add a tag in Immich while this computer is offline, it can't tell until it's back online.

Set `offline_photos` to `0` to keep none. They're deleted the next time the background check runs.

## Over the lock screen

Photos carry on after the screen locks. They're only drawn on top of the real lock screen, so every key goes to the lock, and names and the report menu are hidden. The clock and the town where a photo was taken still show. Press a key or move the mouse before using a fingerprint reader.

Anyone nearby can see the photos without unlocking. Set `locked_minutes` and `locked_minutes_battery` to `0` to stop that. Photos then close within a couple of seconds of locking.

## Settings

These are in `~/.config/photo-screensaver/config.json`. The installer never overwrites yours.

| Setting | Meaning |
|---|---|
| `immich_url` | Your Immich address, such as `http://nas:2283` |
| `vision_url` | Where Ollama is, when it isn't reached through SSH |
| `vision_ssh` | `user@host` of another computer running Ollama. Empty means use `vision_url` |
| `vision_model` | The Ollama model. Changing it rechecks every photo |
| `idle_seconds` | How long before photos start |
| `slide_seconds` | How long each photo stays up |
| `show_names` | Shows who's in each photo, on the photo |
| `show_place` | Shows the town where it was taken, if the photo has a location |
| `clock_format` | The time, in the bottom right corner. `%H:%M` is 24-hour, and empty turns it off |
| `favor_recent_days` | How old a photo is when it comes up half as often as a new one. `0` treats all ages alike |
| `favor_people` | How many times as often photos with faces come up |
| `favor_pets` | How many times as often photos with pets or other animals come up |
| `locked_minutes`, `locked_minutes_battery` | How long photos show over the lock screen, plugged in and on battery |
| `offline_photos` | How many photos to keep on this computer for when Immich can't be reached. `0` for none |
| `pool_target` | Stops checking once this many photos are cleared |
| `hold_unmatched_faces` | Leaves out photos with a face Immich hasn't matched to anyone |
| `only_named_people` | Leaves out people with no name in Immich |
| `near_minutes` | How close in time to a reported photo others are blocked |
| `speak` | Says what each key did, if [Speak Selection](https://github.com/cjoshmartin/speak-selection) is installed |

## What's in here

| Path | What it is | Installed to |
|---|---|---|
| `bin/photo-screensaver` | The command | `~/.local/bin` |
| `lib/saver.py` | The window, keys and report menu | `~/.local/share/photo-screensaver` |
| `lib/screen.py` | The background check | `~/.local/share/photo-screensaver` |
| `lib/core.py` | The rules, and the Immich and Ollama connections | `~/.local/share/photo-screensaver` |
| `plugin/` | Starts it when the computer is idle | `~/.config/omarchy/plugins/josh.photo-screensaver` |
| `systemd/` | Runs the background check | `~/.config/systemd/user` |
| `hypr/photo-screensaver.lua` | Lets photos show over the lock screen | `~/.config/hypr` |

Which photos were checked and reported is kept in `~/.local/state/photo-screensaver`, by photo ID, without any pictures. Saved photos are in `~/.cache/photo-screensaver`.

## Licence

MIT, see [`LICENSE`](LICENSE). This project isn't connected with Immich, Ollama or Omarchy.
