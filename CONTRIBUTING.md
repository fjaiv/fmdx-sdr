# Contributing

Issues and pull requests are both welcome — bug reports, feature requests, new
hardware support, docs fixes, anything. Forking to take the project in your own
direction is fine too; that's what the license is for.

A few things that help:

- For hardware/driver changes, say what you tested on (or didn't — "builds clean,
  untested on real hardware" is a fine PR description; just say so).
- Keep platform-specific code paths together rather than duplicated — e.g.
  `hdradio.py`'s layout-probe loop handles both the Linux and Windows `vendor/`
  layouts from one code path instead of an `os.name` branch. If you're adding
  something that needs to behave differently per platform, prefer that shape.
- `app/` is shared, byte-for-byte, between the Linux and Windows builds. A change
  there needs to make sense on both, or needs a runtime check (see above) rather
  than a build-time one.
- No need to touch `THIRD-PARTY.md` unless you're adding a new vendored
  dependency — if you are, say what license it's under.
