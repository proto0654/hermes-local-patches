# voice-duck

Pauses the video playing in Chrome (YouTube, VK) while a voice input is running, and resumes it
once the transcript has been produced and inserted.

Works for Hermes desktop dictation, Hermes CLI `Ctrl+O`, and superwhisper dictation into any
window (opencode, T3, codex, foot).

## How it works

```
producers ──► shared flock on $XDG_RUNTIME_DIR/voice-duck.lock ──► voice-duck watcher
                                                                        │
                                                    busctl Pause/Play ──┴──► Chrome MPRIS
```

* **Hold** = `flock(LOCK_SH)` on `$XDG_RUNTIME_DIR/voice-duck.lock`, taken for the duration of one
  dictation. The watcher probes with `LOCK_EX|LOCK_NB` every 120 ms. The kernel drops the lock when
  the holding process dies, so a crashed gateway or CLI cannot strand a pause.
  Producers: the Hermes STT lease (desktop) and the CLI push-to-talk pair, both in
  `~/.hermes/hermes-agent` (`tools/voice_duck_hold.py`). The path is the whole ABI.
* **superwhisper** is read from its control socket `$XDG_RUNTIME_DIR/superwhisper/control.sock`
  (no process spawned). Only its dictating phases count: `recording, stopping, transcribing,
  vocabulary, cleaning, delivering`. `warming` extends a hold but never starts one. `cancelled` and
  `failed` are sticky on this build, so anything outside the set is idle.
* **MPRIS**: only `org.mpris.MediaPlayer2.chromium.instance*`, only while it reports `Playing` and
  `CanPause`. `Pause` is confirmed by re-reading `PlaybackStatus`; the confirmed `mpris:trackid` is
  remembered and `Play` is sent only if that same track is still current and still paused. A video
  paused by hand before a dictation stays paused.

## Install

```bash
./install.sh          # ~/.local/bin/voice-duck + ~/.config/systemd/user/voice-duck.service
```

## The switch

`voice.media_pause` (Settings → **Voice** tab, «Пауза видео во время диктовки») turns the whole
behaviour on and off. The daemon reads `~/.hermes/config.yaml` itself, so a flip lands on the next
tick — no `systemctl`, no restart:

```bash
hermes config set voice.media_pause false   # or click the toggle in Settings
voice-duck status                           # {"held": false, "enabled": false, ...}
```

Missing key means **on**. Turning it off also releases a hold that is already active.

## Commands

```bash
voice-duck status        # {"held": false, "enabled": true, "phase": "idle", "player": "org.mpris...instance5726"}
voice-duck hold 5        # hold the lock for 5 s — a pause/resume test without a microphone
journalctl --user -u voice-duck -f
systemctl --user disable --now voice-duck    # remove the service entirely
```

## Tests

```bash
/usr/bin/python3 -m unittest discover -s tests -v    # 19 tests, no pytest needed
```

## Limits

- Chrome only. Other players (mpv, a music app) are deliberately not touched: they are not in the
  request, and pausing them would fight the user's own controls.
- VK depends on Chrome publishing an MPRIS session for the VK player; YouTube is confirmed on this
  box, VK is not.
- A continuous Hermes voice conversation holds the lock for the whole conversation (its lease), so
  media stays paused between utterances. That is the intended reading of "during voice input".
- `VOICE_DUCK_MAX_HOLD` (default 600 s) resumes media even if some producer leaked its lock.
