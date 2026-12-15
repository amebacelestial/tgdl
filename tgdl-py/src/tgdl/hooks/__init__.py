"""Hooks: programs of the user's own that tgdl runs when something has happened.

The user names, per event, a program and its fixed arguments in ``config.json``::

    "hooks": {
        "file": [".venv/Scripts/python.exe", "examples/hooks/log_files.py"],
        "sync": ["powershell.exe", "-NoProfile", "-File", "examples/hooks/notify_windows.ps1"],
        "timeout": 300
    }

- ``file``: one file of a channel became complete in this run (at its final place on the
  disk, or recorded on the drive);
- ``channel``: one download run of a channel ended (also with failures, or cancelled);
- ``sync``: a sync round ended, after its summary.

What happened reaches the program as one JSON document on its standard input
(`tgdl.hooks.events`) and a few environment variables. Nothing a channel wrote is ever put on
its command line, which holds only the user's own words, and no shell is involved.

- `config` reads the ``hooks`` key of ``config.json`` (no other tgdl module is imported, so
  `tgdl.config` can use it);
- `events` makes the documents and the environment, as pure functions of the run's data;
- `process` is the only place where a process is started (`run_process`);
- `runner` runs the hooks one at a time, in order, off the download's path (`HookRunner`) and
  collects what one download run of a channel says (`ChannelHooks`).

`tgdl.app.hooks` connects them to a session of `App`.
"""
