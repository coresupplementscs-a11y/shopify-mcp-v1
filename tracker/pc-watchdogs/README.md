# PC watchdogs (copies kept here so they are backed up)

These two scripts run on the owner's PC from Windows Task Scheduler, not on Railway.
The tracker never imports them. The live files are in `C:\Users\pc\Documents\`; after
changing one there, copy it back here and commit.

- `internal_watchdog.py` + `config.json`: live at `Documents\internal-watchdog\`, task
  "Core Internal Watchdog", every 15 minutes. Read-only checks of the PC, local tools,
  scheduled jobs, money files and the P&L. Posts each run to `/hub/api/internal-watchdog`
  (the "Internal systems" section of the hub) and pops a Windows alert when a check turns red.
  `--dry` prints the table, `--break <check|group|all>` bends a check's inputs to prove it fires.
- `tracker_alarm.py`: live at `Documents\tracker-alarm\`, task "Core Tracker Alarm", every
  15 minutes. Watches the tracker's /health and its watchdog, and the internal watchdog's last run.

Neither file holds a secret: the admin token is read at run time from the owner's secrets file.
