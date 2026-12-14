# Instructions for AI agents

This repository is the Xenia360 patch catalog: Xenia patch files
(`patches/<TITLEID> - <Title> (Xenia360).patch.toml`) that Xenia360 downloads
for its users.

Before doing anything, read **WORKFLOW.md** (the process and rules) and
**RECIPES.md** (how to find each kind of patch from the code alone). It has the rules, the tools and
the step-by-step process. The rules that matter most:

- Never publish a patch the player hasn't tested in-game. Repository copies
  use `is_enabled = false`.
- Ask the player before attaching a debugger (`tools/xmem.py watch`), and keep
  it short. Don't write to a running game's memory.
- Touch only the patch files in Xenia's `patches` folder; leave saves,
  profiles, configs and Steam alone.
- All of a game's patches go in one file, each with comments explaining what
  the original code does and what the change does.
- Validate with `python3 tools/x360patch.py check IMAGE PATCHFILE` before
  committing.
