# Patch recipes: finding patches from the code alone

How to find the common kinds of patches **without running the game**, with
REA (or Ghidra) on the decompiler file and `tools/x360patch.py`. Every
recipe here was used on a real game (Dead Space 2, Castlevania: Lords of
Shadow). Read `WORKFLOW.md` first for the rules.

Addresses in the examples are Dead Space 2 (Title Update 1); every game is
different, so they show the *shape* to look for, not values to reuse.

## Goals, not names

A request like "Infinite Money" is a goal: apply it to the game's own version
of the idea (gold, souls, red orbs, credits, scrap) and name the patch the way
the game does ("Infinite Red Orbs"). Ammo can be bullets, arrows, magic or
throwables; health can be lives or shields. If a game has nothing like it,
skip it and say why. Don't patch something unrelated instead.

## 0. Before any recipe

1. **Open the game.** In REA: `open_binary` on the decompiler file
   (`<work>/<TITLEID>/<TITLEID>.elf`, made by Patch Studio → Setup → step 3, or
   `x360patch elf`), provider `ghidra`. The first analysis takes a few minutes.
2. **Search text first.** Game code has no function names, but its text does:
   engine debug names (`CMD_SetFOV`, `m_health`, `MSG_UnlimitedAmmoOn`), state
   names (`tryPurchase`), script (Lua) function names (`GetPlayerHealth`),
   file names (`Video/Konami.bik`). Use REA `search_strings`, or
   `x360patch strings IMAGE 'regex' --refs`.
3. **From a string to its code**: REA `xrefs` on the string's address, or
   `x360patch refs IMAGE ADDR`. If nothing references it directly, it sits in
   a table: `x360patch refs` also lists data pointers to it, and you follow
   those.
4. **Read the function**: REA `procedure_pseudo_code`, and
   `x360patch dis IMAGE START END` for exact instructions (REA can't
   decompile functions that use VMX128 vector instructions).
5. **Who calls it**: REA `procedure_callers`, or `x360patch callers IMAGE ADDR`.
   Functions only reached through a method table show 0 callers; find the
   table with `x360patch refs IMAGE <function>` (a data pointer).
6. **Write the patch** with `x360patch patch IMAGE … --save PATCHFILE`, check it
   with `x360patch check`, and ask the player to test.

## 1. Infinite ammo / infinite money / infinite items

The value lives in a field (`ammo at weapon+0x37C`, `credits at
inventory+0x28`, `stack count at item+0x258`). Somewhere one function lowers
it. Patch that one place.

**Find it:**
- **Strings**: `ammo`, `clip`, `Unlimited`, `FreeReload`, `credits`,
  `money`, `CreditsSpent`, `Price`, `UseItem`, `consum`, `stack`. Developer
  cheats are gold: `MSG_UnlimitedAmmoOn` meant the game already had an
  unlimited-ammo flag.
- **Spend function shape**: `if (amount >= value) value = 0; else value -= amount;`
  in PowerPC:
  ```
  lwz  r11, 0x28(r3)      ; load the value
  cmplw cr6, r4, r11
  bgt  cr6, set_zero
  subf r11, r4, r11       ; value - amount
  stw  r11, 0x28(r3)      ; store it back
  ```
  Messages sent from it are a good sign (`iMsgSPCreditsSpent` was sent from
  inside SpendCredits).
- **Use / consume shape**: an item's effect is applied, then a "set count"
  call with `count - 1` (`li r10, 1` … `subf r4, r10, r11` … `bl SetStackCount`).

**Patch** (pick the smallest):
- Branch past the store(s): `bgt cr6, …` → `b <after the stores>` (Infinite Credits).
- Subtract 0 instead of 1: `li r10, 1` → `li r10, 0` (Unlimited Items).
- Take the game's own "unlimited" path: if the function checks a cheat flag
  first, branch to that path unconditionally (Infinite Ammo:
  `0x826D2624` → `b 0x826D263C`, the `return 1` taken when the flag is set).
- A setter that is also used for gains (`SetNodes`, `SetHealth`) needs a
  code cave: only store when the new value is not lower (Infinite Nodes).

## 2. Invincibility / infinite health

Health is usually a float in a health component (`+0xE8`, max `+0xE4`), set
through one `SetHealth`, with `ApplyDamage` computing `health - damage`.

**Find it:**
- Script functions `GetPlayerHealth`, `SetHealth`, `IsDead`: the Lua binding's C
  function reads the player's health field directly, which tells you the
  component and offset.
- Strings `HealthComponent`, `Damageable`, `Invincible`, `No_Death`, `GodMode`.
- The component's method table (`x360patch refs` on a method) lists
  `SetHealth` / `ApplyDamage` side by side.

**Patch:** enemies often share the same class, so don't just skip damage. Use
a cave in `SetHealth`:
1. Compare `this` with the player's component (get it the same way the
   script function does).
2. If it's the player and the new value is lower, keep the current health.

See the Invincibility patch in the Dead Space 2 file for complete, tested
code.

## 3. One-hit kills

Enemies usually have their own damage function (Dead Space 2:
`DismemberableHealthComponent`). It copies the incoming hit into a local
struct, then applies it.

**Patch:** hook right after the copy, and if the copied damage is above 0,
set it to 1e9 (`lis r11,0x4E6E; ori r11,r11,0x6B28; stw r11,<offset>(r1)`).
Patching the copy keeps the original hit unchanged; the original may also be
applied to the player.

## 4. 60 FPS / unlock FPS

Most 30 FPS games tell the GPU to present every **2** vertical blanks.

**Find it:**
- Look for a tiny setter that stores an interval into a global and is called
  once at startup with `li r3, 2`.
- Or start from the present / vblank code: the wait loop compares a vblank
  counter with that interval, and skips the wait when it is 0.
- D3D presentation code is in the static D3D library; look for functions
  that write the `PresentInterval` into the device or ring buffer.

**Patch:**
- **60 FPS**: `li r3, 2` → `li r3, 1`.
- **Unlock FPS**: `li r3, 0`, with VSync off in Xenia. Both write the same
  address, so tell users to enable only one.

Always check the game logic still runs at the right speed. If it speeds up,
the game ties its updates to frames, and a frame-time constant (1/30 →
1/60) must change too.

**120 FPS**: the 60 FPS patch plus Xenia VSync off and frame limit 120.

## 5. Skip intro logos

**Find it:** search the video names: `\.(bik|wmv|xmv|usm|sfd)`, `logo`,
`legal`, `intro`, `startup`, the publisher and studio names. The code that
references them plays them in sequence through one "play movie" function,
then sets a "logos done" flag.

**Patch:**
- Jump from the start of the sequence straight to where the flag is set and
  the function returns. Castlevania: `0x825A9660` → `b 0x825A9724`.
- Or take the game's own "already seen" path (Dead Space 2: the boot screen
  checks an "intro shown" bit).

Keep any code that sets state the menu needs.

## 6. Disable motion blur, depth of field, bloom, vignette

Post-processing is usually a pass per effect, with shader parameter names as
strings: `MotionBlur_*`, `dof_params`, `bloom_*`, `gWeightBloom`,
`vignette*`.

**Find it:**
1. Find the function that looks the parameter names up and stores their
   handles into an object (`stw r3, OFF(r31)` after each name).
2. Find the code that later reads `OFF` to set the constant. That's the pass
   (it calls the "draw full-screen pass" function).

**Patch** (choose what the code supports):
- **Effect strength to zero**: the pass computes its strength from flags or
  settings. Force the branch that gives 0 (Disable Depth of Field: two
  `beq` → `b`).
- **Skip the pass the way the game does**: many passes return early when the
  effect would be invisible. Make that early return unconditional (Disable
  Bloom: `li r3,0; blr` at the start of the pass; both callers handle 0).
- **Animation-driven effects** (motion blur): find where the effect is
  switched on and take the "amount is zero" branch.

Don't skip a pass that also produces the final image: check its callers.

## 7. Field of view

**Find it:**
- Look for the default (`DEG_TO_RAD(60.f)` = 1.0472, or 70°/90° in radians),
  and `CMD_SetFOV`, `m_fov`, `SetFov`.
- Projection settings blocks look like `[near, far, fov, aspect]`
  (0.1, 1024, 1.0472, 1.7778).
- The value that matters is the camera's *final* FOV, used where the
  projection matrix is built (`cot(fov/2)`).

**Patch:** multiply the final FOV in that function. Use a cave that loads a
scale constant and `fmuls` before the projection math. Expose one patch per
step (+10%, +20%), each a separate `[[patch]]` writing the same addresses,
and say "enable only one". Not finished for Dead Space 2 (see WORKFLOW.md).

## 8. When the code alone isn't enough

Ask the player for one short session:
- **Live memory** in Patch Studio finds the value (ammo, credits).
- **Find the code that changes it** (a watchpoint of up to 15 s) gives the
  return address next to the writing code.

Then continue statically from there.

## Reporting back to the player

For every patch, tell the player:
- the patch name;
- what it should do;
- **exactly how to test it** ("buy something: credits stay the same");
- anything to watch for (a boss that may not die, menus that may break).

Never publish: the player tests first, then publishes from Patch Studio.
