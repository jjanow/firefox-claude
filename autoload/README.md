# Load the add-on at every Firefox start

Release Firefox only keeps signed add-ons, and a temporary add-on is gone after a restart. These two files make
Firefox load the add-on as a temporary add-on by itself each time it starts, with no signing:

- `autoconfig.js` goes to `<firefox>/defaults/pref/` and tells Firefox to run the config file below.
- `firefox-claude.cfg` goes to `<firefox>/` and calls `AddonManager.installTemporaryAddon` on
  `firefox-extension/` once the UI starts. `install.sh` writes this checkout's add-on folder into it;
  run it again if the repo moves.

`./install.sh` copies both (it uses `sudo`; `FIREFOX_DIR` overrides `/usr/lib/firefox`). Restart Firefox afterwards.
The add-on is read from the source folder at each start, so a rebuilt extension is picked up by a restart.

To undo, remove the two installed files. Tested with Firefox 161 on Linux.
