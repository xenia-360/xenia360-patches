# Xenia360 patches

Game patches for the [Xenia](https://github.com/xenia-canary/xenia-canary)
Xbox 360 emulator, made for the Xenia360 dashboard. Xenia360 lists the files
here on each game's Patches tab (next to the Xenia Canary community catalog)
and downloads one when you pick it. They also work by hand: copy a file into
Xenia's `patches` folder.

Layout and format match
[xenia-canary/game-patches](https://github.com/xenia-canary/game-patches):
`patches/<TitleID> - <Game> (Xenia360).patch.toml`, one `[[patch]]` table per
option, all shipped with `is_enabled = false`.

Every patch names the module `hash` it was made for (the "Module Hash" Xenia
logs at launch). A game with a title update installed runs different code, so
patches are made against the version Xenia actually runs.

| Game | Title ID | Version | Patches |
|------|----------|---------|---------|
| Dead Space 2 | 454108DF | Title Update 1 | 60 FPS, Infinite Ammo, Disable Motion Blur, Skip Intro Logos, Invincibility, Infinite Stasis, Infinite Air, One-Hit Kills, Unlock FPS, Disable Depth of Field, Disable Bloom, Infinite Credits, Infinite Nodes, Unlimited Items |
| Castlevania: Lords of Shadow | 4B4E0809 | Title update (TU_15KS209) | Skip Intro Logos, Infinite Life, One-Hit Kills, 60 FPS, Unlock FPS, Disable Motion Blur, Disable Depth of Field |
| Alan Wake | 4D530805 | Base game (no title update) | Infinite Ammo, Player Invulnerable, Infinite Flares, Infinite Batteries, One-Hit Kills, 60 FPS, Unlock FPS, Skip Intro Logos, Disable Motion Blur (**not yet tested in game**) |

The Alan Wake patches were checked against the game's code but have not been
played with yet. If one misbehaves, please [open an issue](https://github.com/xenia-360/xenia360-patches/issues).
Enable only one of 60 FPS and Unlock FPS (Alan Wake and Castlevania).

For 120 FPS in Dead Space 2, turn on the 60 FPS patch, turn **VSync off** and set **Frame limit =
120** in Xenia360 (game page > Game settings).

## Making patches

`WORKFLOW.md` explains how these patches are made, step by step: getting a
game's code, finding what to change, writing and checking the patch, testing
it with a player and publishing it. The tools are in `tools/`:

- `x360patch.py`: inspect a game's code image, build a Ghidra/REA-ready ELF,
  assemble PowerPC, and generate and check patch TOML.
- `xmem.py`: read-only memory search in a running Xenia, and a short
  hardware watchpoint (Linux).
- `x360dump/`: unpacks a game's code image (ISO, GoD, XBLA, ZAR), applying its
  title update.
- `studio.py`: **Patch Studio**, a desktop app for all of the above. Start it
  with `./studio.sh` (Linux) or `studio.bat` (Windows); see `STUDIO.md`.
