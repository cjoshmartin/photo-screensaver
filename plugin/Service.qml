import QtQuick
import Quickshell
import Quickshell.Io
import Quickshell.Wayland

// Starts ~/.local/bin/photo-screensaver after idle_seconds (in ~/.config/photo-screensaver/config.json).
// Omarchy's own timer is off for this (idle.screensaver is 0 in shell.json); it still locks the screen.
Item {
  id: root

  property var shell: null
  readonly property string command: Quickshell.env("HOME") + "/.local/bin/photo-screensaver"
  property int seconds: 150

  // Retiming a live IdleMonitor can leave it silent, so it's switched off for a moment around a change
  onSecondsChanged: rearm.restart()

  function readSettings() {
    try {
      var n = Number(JSON.parse(settings.text()).idle_seconds)
      if (isFinite(n) && n >= 10) root.seconds = Math.floor(n)
    } catch (error) {
      // no settings file yet, or one being edited: keep the last good value
    }
  }

  FileView {
    id: settings
    path: Quickshell.env("HOME") + "/.config/photo-screensaver/config.json"
    watchChanges: true
    printErrors: false
    onLoaded: root.readSettings()
    onFileChanged: reload()
  }

  Timer { id: rearm; interval: 200 }

  IdleMonitor {
    id: idle
    enabled: !rearm.running
    timeout: root.seconds
    respectInhibitors: true
    onIsIdleChanged: {
      if (isIdle) start.running = true
      else active.running = true
    }
  }

  // "idle" checks stay-awake, the screensaver switch and the lock before showing anything
  Process { id: start; command: [root.command, "idle"] }
  Process { id: active; command: [root.command, "active"] }
}
