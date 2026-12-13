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
| Dead Space 2 | 454108DF | Title Update 1 | 60 FPS, Infinite Ammo |
