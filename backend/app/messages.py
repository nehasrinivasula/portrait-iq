"""Wording shared by several routes, so the same problem reads the same everywhere.

Everything Portrait IQ holds is removed when the engineer signs out or the session times out, so a "not found"
almost always means the data went with the session. Each message says that, then what to do."""

GONE_NOTE = "Runs, logs, devices and exports are removed when you sign out or your session times out."

RUN_GONE = f"That run isn't here any more. {GONE_NOTE} Start a new run."
EXPORT_GONE = f"That export isn't here any more. {GONE_NOTE} If the run is still listed, export it again."
DEVICE_GONE = "That device isn't in your list any more. The list lasts as long as your session. Search for devices again."
TASK_GONE = f"That background task isn't here any more. {GONE_NOTE} Start it again."
LOGS_GONE = f"Those logs aren't here any more. {GONE_NOTE} Pull or import them again."
UPLOAD_GONE = "That uploaded file isn't here any more. Upload it again."

# Settings only the person who deploys Portrait IQ can change. Say so, and that the rest still works.
ASK_ADMIN = "Ask whoever looks after Portrait IQ to turn it on; your other tools still work."
ASK_ADMIN_SET = "Ask whoever looks after Portrait IQ to set it; your other tools still work."
