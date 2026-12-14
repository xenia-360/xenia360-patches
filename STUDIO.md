# Xenia360 Patch Studio

A desktop app for making, testing and publishing Xenia game patches. It
reads your games from Xenia360's library, so there's nothing to set up per
game.

## Start it

- **Linux**: `./studio.sh` in this folder. The first start sets everything
  up (a few minutes, internet needed once). `./studio.sh --install` also
  adds "Xenia360 Patch Studio" to your app menu.
- **Windows**: double-click `studio.bat`.

You need Python 3.11 or newer. Xenia360 should be installed and have your
games in its library.

## The easy way: let your AI do it

1. **Pick a game** on the left.
2. **AI agent tab**: tick the patches you want (Infinite Ammo, 60 FPS, Skip
   Intro Logos, …) and press **Start AI agent**.
3. The Studio prepares the game (unpacks its code, works out the version
   hash, makes the decompiler file), then opens a terminal that runs
   **opencode** with your model and REA, **one goal at a time, each in a fresh
   session**. A small local model stays fast and focused that way; ticking 10
   boxes into one session fills its context and slows it right down.
   **Thinking** (next to the model) sets how hard it thinks: `high` is the
   default; `xhigh` is slower and fills the context faster.
   The terminal shows **everything the AI does**: its thinking, each tool call
   with a short result, its messages and token use. While it is busy, a
   ticking "working: 1m20s since the last update" line shows it is still
   alive. The raw events are also saved to `ai-log-N.jsonl` in the game's
   work folder.
4. The AI finds the patches **from the game code, without the game running**,
   following `RECIPES.md`. It saves each patch to your test file, switched on,
   and tells you how to test it.
5. Play the game to test, then publish the ones that work from the
   **Patches** tab.

The AI runs as an opencode agent called `xenia360-patcher`, configured only
for this folder:
- It may use REA's analysis tools and the Studio's command-line tools.
- It can read the game's work folder and write your Xenia patches folder.
- It can't commit or publish, and it asks before attaching a debugger.

Choose its model in the tab. On context: 32k is enough for intro skips and
"spend" patches; 64k or more for ammo, health and FPS; 128k+ for graphics,
FOV and code caves.

No opencode? **Copy task for another AI** copies the same instructions for any
AI that can run commands and use REA or Ghidra.

## Make a patch yourself, step by step

1. **Pick a game** on the left.
2. **Setup tab**:
   1. Choose the title update you play with, or "None".
   2. Press **Prepare game code**. The Studio unpacks the game's code and
      works out its version hash. Xenia only uses a patch file whose hash
      matches.
3. **Find what to change**:
   - **Explore code**: search the game's text ("Ammo", "Health", "FOV",
     "Invincible") and double-click a result to read the code that uses it.
     Double-click a branch to follow it; **Back** returns. **Callers** and
     **References** show where something is used.
   - **Live memory** (Linux, while the game runs):
     1. Type a number you see in the game, for example your ammo, and press
        **First search**.
     2. Change it in the game (shoot), type the new number and press
        **Search again**. Repeat until only a few results are left.
     3. Select one and press **Find the code that changes it**, then change
        the value in the game within the countdown. This briefly attaches a
        debugger; the game may stutter for those seconds.
4. **Make a patch tab**:
   1. Give the patch a name and description.
   2. Add a row per change: the address and the new PowerPC instructions,
      for example `nop`, `blr`, `li r3, 1` or `b 0x82B08920`. **Use in new
      patch** in Explore fills a row for you.
   3. The preview shows the original and the new instructions. **Add row at
      next free cave** gives you free space for longer code.
   4. Press **Save to my patch file**. The patch is saved switched on, in your
      own Xenia patches folder.
5. **Test**: restart the game. Xenia applies patches when a game starts.
6. **Patches tab**:
   - Switch patches on or off for testing, **Edit** or **Delete** them, and
     **Check file** to validate the whole file.
   - When a patch works, **Publish** sends it to the public catalog,
     switched off by default, so every Xenia360 user can turn it on.

## What the AI knows

- `RECIPES.md`: how to find each kind of patch from the code alone, with real
  examples.
- `AGENTS.md`: the rules.
- `WORKFLOW.md`: the full process and the Dead Space 2 worked example.

It uses the same tools from the command line (`tools/x360patch.py`,
`tools/xmem.py`, `tools/bin/x360dump`), so anything it does shows up in the
Studio, and the reverse.

## Where things are

- **Your test patches**: Xenia's `patches` folder
  (`~/.local/share/Xenia/patches` on Linux), one file per game:
  `<TITLEID> - <Game> (Xenia360).patch.toml`.
- **Unpacked game code and decompiler files**:
  `~/.local/share/xenia360-patch-studio/<TITLEID>/` (Windows:
  `%LOCALAPPDATA%\Xenia360PatchStudio`).
- **The public catalog**: `patches/` in this repository.
