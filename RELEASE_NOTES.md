## What's New in v2.2.1

- **Per-Game `.ZSO` Compression & Immediate Temp Cleanup:** Auto Pilot now compresses one game at a time into `%TEMP%`, copies it to your OPL `CD/` or `DVD/` folder, and deletes the temporary `.ZSO` immediately before moving to the next game—preventing large batches from filling up your `C:` drive.
- **Skip Existing Games Before Compressing:** If the target `.ZSO` already exists on the OPL drive, Auto Pilot skips it immediately without compressing it first.
- **Clean `.ISO` Fallback:** If `ziso.exe` fails on a disc, the partial temp file is removed cleanly and Auto Pilot falls back to copying the original `.ISO` with its `.iso` extension.
