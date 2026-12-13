# Making Xenia360 patches: the workflow

This is the process used to build the patches in this repository, written so an
AI agent (or a person) can continue it on their own. It covers finding what to
change in a game's code, writing the patch, testing it with the player and
publishing it.

Patches here are ordinary Xenia patch files. Xenia Canary and Xenia Edge apply
them when the game starts, and Xenia360 downloads them from this repository
and shows them on each game's **Patches** tab.

---

## 1. Ground rules

These keep the player's games, saves and PC safe. Follow them every time.

1. **Never publish an untested patch.** A patch goes into the repository only
   after the player has confirmed in-game that it works. Until then it lives
   only in the player's local patch file.
2. **Repository copies are switched off** (`is_enabled = false`). Players
   turn patches on themselves. The player's local copy can be switched on
   for testing.
3. **Ask before attaching a debugger** (`xmem.py watch`) to a running game.
   Keep every attach short: the tool stops after at most 15 seconds. A long
   attach once slowed a game to 4 FPS. Run `xmem.py clear` if anything is
   interrupted.
4. **Memory reads are fine; memory writes are not.** `xmem.py scan` and
   `peek` only read. Don't write to a running game's memory.
5. **Don't touch the player's other files.** Change only the patch file in
   Xenia's `patches` folder. Saves, profiles, Xenia's config and Steam are off
   limits. Work in a scratch folder for everything else.
6. **One file per game.** All of a game's patches go in the same file, named
   `<TITLEID> - <Title> (Xenia360).patch.toml`, the way the Xenia Canary
   patch collection does it.
7. **Explain every patch in comments**: what the original code does, which
   function it is in and what the change does. The next person needs that to
   fix the patch if a game update moves it.
8. **Be honest with the player.** If something can't be patched in code (for
   example, values that come from the game's data files), say so instead of
   shipping something that half works.

---

## 2. One-time setup

- **Python 3.11+** with `pip install capstone keystone-engine`. These are the
  disassembler and assembler used by `tools/x360patch.py`.
- **Rust** (stable): to build `tools/tutool` and to run Xenia360's image dump.
- **The Xenia360 source**: `git clone https://github.com/xenia-360/Xenia360`.
  Its `dump_image` test unpacks a game's code from ISO, GoD or XBLA packages.
- **A decompiler**: Ghidra 11+ (free). REA's Ghidra provider also works with
  the ELF file this toolkit makes. Without a decompiler you can still work
  from `x360patch dis` disassembly, but it's much slower.
- Build the title-update tool once:

  ```sh
  cargo build --release --manifest-path tools/tutool/Cargo.toml
  # binary: tools/tutool/target/release/tutool
  ```

---

## 3. The process

### Step 1: identify the game and its module hash

A patch only applies to one exact build of a game's code, identified by its
**module hash**.

1. Have the player start the game once, with its title update installed if
   they use one.
2. Open Xenia's log (`xenia.log` next to the Xenia binary; for builds that
   Xenia360 installed, that's `~/.local/share/xenia360/xenia/<canary|edge>/<version>/`
   on Linux) and find:
   ```
   Module Hash: D3BEE0E8EF6F6C52
   ```
3. Note the **Title ID** (8 hex digits) shown on the game page in Xenia360 or
   in the log.

If the game has a title update (TU), the hash belongs to the **updated**
code. Patch the updated code, not the disc version: addresses differ between
the two.

### Step 2: get the game's code image

Dump the decrypted, decompressed code from the game file:

```sh
cd Xenia360
# Linux build helpers (Fontconfig/ALSA shims on immutable distros like Bazzite)
source ./linux-build-env.sh && xenia360_fontconfig_env && xenia360_alsa_env
XENIA360_DUMP_IMAGE="/path/to/Game.iso|/tmp/work/game.bin" \
XENIA360_DUMP_XEXP="/path/to/title-update-package" \
  cargo test --release dump_image -- --ignored --nocapture
```

This writes:
- `game.bin`: the base image;
- `game.bin.xex`: the original `default.xex`;
- `game.bin.xexp`: only if a title update package was given.

Title update packages are in Xenia's content folder:
`content/<profile or 0000000000000000>/<TITLEID>/000B0000/`.

If there is a title update, apply it:

```sh
tools/tutool/target/release/tutool game.bin.xex game.bin game.bin.xexp game_tu.bin
```

From here on, **IMAGE** means the image that matches the module hash:
`game_tu.bin` with a TU, `game.bin` without.

Check it:

```sh
python3 tools/x360patch.py info IMAGE
```

This prints the sections, the range Xenia treats as code, and the **free
cave space**: zeroed bytes after `.text` that are still inside Xenia's code
pages, where new code can go.

### Step 3: make the analysis file and open it

```sh
python3 tools/x360patch.py elf IMAGE /tmp/work/game.elf
```

The ELF keeps the real addresses. It does two things for the decompiler:
- It adds a symbol for every function listed in `.pdata`, so the decompiler
  also finds functions only reached through method tables.
- It replaces calls to the compiler's register save/restore helpers with
  no-ops, so the decompiler doesn't treat every function as never returning.
  This edit is **only in the analysis file**: never copy those words into a
  patch.

Open it in Ghidra (PowerPC big-endian 64-bit; Ghidra picks it up from the
header) or with REA (`open_binary` with provider `ghidra`). Functions that use
the Xbox's VMX128 vector instructions sometimes fail to decompile; read those
with `x360patch dis`.

### Step 4: find what to change

The game's code has no symbols, but its **text strings** are rich. These
techniques worked on Dead Space 2 and are common in Xbox 360 engines:

| Technique | How |
|---|---|
| **String anchors** | `x360patch strings IMAGE 'Health\|Ammo\|Stasis' --refs` shows the text and the code that uses it. Engine debug names (`CMD_Set…`, `MSG_…`, `m_…`, state names) survive in retail builds. |
| **Script (Lua) bindings** | Names like `GetPlayerHealth` are registered next to a pointer to their C function (look for `lis/addi` right after the name). That function shows exactly where the value lives (for example `HealthComponent + 0xE8`). |
| **Developer cheats** | Look for `Unlimited…`, `Invincible`, `FreeReload`, `God`. Often a flag the game already checks: make the check always pass (that's how Infinite Ammo works). |
| **Component lookups** | Engines fetch components by a type id (`GetComponent(entity, id)`). The same lookup appears wherever that component is used, which leads to its methods. |
| **Method tables** | `x360patch refs IMAGE <function>` also lists data pointers to a function, which leads to its class's method table and its siblings (SetHealth sits next to ApplyDamage). |
| **Field writers** | Once you know a field offset (health at `+0xE8`), search for stores to it (`stfs fX,0xE8(rY)`) and read those functions. |
| **Live values** | When the code is hard to follow, find the value in memory while the game runs. Ask the player for a number on screen (ammo, credits), then run `xmem.py scan new 10`. After it changes, run `xmem.py scan next 9`, and repeat until a few addresses remain. With the player's OK, `xmem.py watch <guest addr> --seconds 10` while they do the action shows the code that writes it. |
| **Frame limiter** | Look for the "present"/vblank code and the number of refreshes it waits per frame (often a `li r3, 2` passed to a setter). |

Use the decompiler to confirm the meaning before patching. Read the callers
(`x360patch callers`) to make sure a change affects only what you intend. For
example, the player and enemies can share a health class: check which
objects reach the code.

### Step 5: design the change

Prefer the smallest change that does the job:

| Pattern | Example | Typical words |
|---|---|---|
| Flip or skip a branch | Skip the intro: take the game's own "intro already seen" path | `b <target>` instead of `beq` |
| Remove a store | Air never drains: nop the `stfs` that writes the lowered value | `nop` (`0x60000000`) |
| Return early | Stasis is never spent: the spend function returns at once | `blr` (`0x4E800020`) |
| Change a constant | 60 FPS: wait 1 refresh instead of 2 | `li r3, 1` |
| **Code cave** (hook) | Invincibility: run extra checks, then continue | `b <cave>` at the hook, new code in free space |

**Code caves:**
- Put new code in the free space from `x360patch info`. Use
  `x360patch caves IMAGE PATCHFILE` to get the next free address, so patches
  don't overlap. Start each cave on a 16-byte boundary.
- The hook replaces one instruction with `b cave`. The cave must run that
  replaced instruction itself (or recreate its effect) and end with
  `b <hook + 4>`.
- Follow the PowerPC calling convention:
  - You may freely use `r0`, `r11`, `r12`, `f0`, and `cr0`/`cr1`/`cr5`–`cr7`
    **when they are dead at the hook**. Check the next instructions: they
    must overwrite the register before reading it.
  - If the cave calls other game functions, it needs its own stack frame:
    1. `mflr r12; stw r12,-8(r1); stwu r1,-0x60(r1)`;
    2. save any argument registers (`r3`–`r10`, `f1`–`f8`) that the hooked
       function still needs;
    3. make the calls;
    4. restore the arguments;
    5. `addi r1,r1,0x60; lwz r12,-8(r1); mtlr r12`.
  - At a function's first instruction (usually `mflr r12`), you can branch
    to the cave and come back with `b <function + 4>` while `r12` = LR, as
    the Invincibility patch does.
- Prefer `x360patch asm` to hand-encoding, and always read the disassembly
  of the result.

### Step 6: write the patch

```sh
python3 tools/x360patch.py patch IMAGE \
  --name "Infinite Air" --desc "Isaac's air supply never drains in vacuum." \
  --at 0x825CF324 "nop" \
  --comment "0x825CF324 (PlayerAir update 0x825CF2B8): stfs f10,0x74(r31) -> nop." \
  --comment "Air (+0x74) only drops here (air -= rate +0x58 each interval)."
```

`patch` assembles the code, refuses addresses outside Xenia's code range,
prints the original → new disassembly for review and outputs a `[[patch]]`
block. Add the block to the player's local file (switched on for testing):

- Linux: `~/.local/share/Xenia/patches/`
- Windows (portable Xenia): the `patches` folder next to the Xenia exe

Then validate the whole file:

```sh
python3 tools/x360patch.py check IMAGE "<path>/<TITLEID> - <Title> (Xenia360).patch.toml"
```

### Step 7: test with the player

1. The player restarts the game. Patches load at start, not while it runs.
2. In `xenia.log`, look for
   `Patcher: Applying patch for: <Title>(<TITLEID>) - <patch name>`.
3. Give the player a short, concrete test for each patch, for example "let an
   enemy hit you three times; the health bar should stay full; then use a med
   pack". Also ask them to watch for side effects: crashes, softlocks, enemies
   that can't die, cutscenes that break.
4. If something is wrong, fix or drop the patch. Never publish it "to see".

### Step 8: publish

1. Copy the tested block into
   `patches/<TITLEID> - <Title> (Xenia360).patch.toml` in this repository with
   `is_enabled = false`. Create the file if needed, with this header:
   ```toml
   title_name = "Dead Space 2"
   title_id = "454108DF"
   hash = "D3BEE0E8EF6F6C52" # default.xex with Title Update 1 (version 0.0.2.3)
   ```
2. Run `x360patch check` on the repository file.
3. Commit with a message that names the game and the patches, then push.
   Xenia360 users see the patch the next time they open the game's Patches tab.

---

## 4. Patch file reference

- **File name**: must match `^[A-Fa-f0-9]{8}.*\.patch\.toml$`, or Xenia
  ignores the file.
- **Header keys**: `title_name`, `title_id`, `hash`. More than one hash is
  allowed if the same addresses work for several builds:
  `hash = ["A…", "B…"]`.
- **Each `[[patch]]` has**: `name`, `desc`, `author`, `is_enabled`, and one or
  more value tables.
- **Value types** Xenia supports (from its `patch_db.h`): `be8`, `be16`,
  `be32`, `be64`, `f32`, `f64`, `string`, `u16string`, `array`. Each is an
  `address` / `value` pair, for example:
  ```toml
  [[patch.be32]]
      address = 0x825cf324
      value = 0x60000000
  ```
- Xenia applies every enabled patch once, when the module loads.

---

## 5. Worked example: Dead Space 2 (454108DF)

Module hash `D3BEE0E8EF6F6C52`: `default.xex` with Title Update 1. Every
address below is in the updated code.

**Published patches:**

| Patch | What was changed |
|---|---|
| 60 FPS | Frame limiter setup `li r3,2` → `li r3,1` at `0x822B0FAC`. The setter at `0x82910568` stores the vblank interval; `0` means don't wait at all. |
| Infinite Ammo | The ammo use/add function at `0x826D25B0` already honours a developer "unlimited ammo" flag (player field `+0x3DC`, bit 22). The branch at `0x826D2624` always takes that path. |
| Disable Motion Blur | The blur update at `0x824ED820` only switches blur on when the amount is above 0. The branch at `0x824ED874` always takes the "zero" path. |
| Skip Intro Logos | The boot screen at `0x8265B270` takes the game's own "intro already shown" path (branch at `0x8265B4B0`). |
| Invincibility | Hooks `HealthComponent::SetHealth` (`0x8279DB80`). A cave at `0x82B08860` gets the local player's HealthComponent the same way the script function `GetPlayerHealth` (`0x82782E20`) does: `GetPlayerEntity(0)` `0x8245E688`, then `GetComponent` `0x82547E38` with the type byte at `0x82D9A806`. For that component only, it keeps the current health when the new value is lower. |
| Infinite Stasis | `SpendStasis` at `0x82770768` → `blr`. Stasis energy is at HealthComponent `+0xF0` (max `+0xF4`). |
| Infinite Air | The PlayerAir update at `0x825CF2B8` lowers air (`+0x74`) only at `0x825CF324`, which becomes `nop`. |

**Built, waiting for the player's test** (in the player's local file):

| Patch | What was changed |
|---|---|
| One-Hit Kills | *(tested and published)* necromorph damage `0x827A15C0`, hook `0x827A15E8`, cave `0x82B088F0` sets damage above 0 to 1e9. |
| Disable Depth of Field | DOF settings `0x82498BF0` fill `dof_params` for the DOF pass (`0x82499150`, technique 9). Near/far blur strengths come from flags `0x82C896F4` bits 2/1; the branches `0x82498C9C` and `0x82498CC0` always take the "strength = 0" side. |
| Disable Bloom | Bloom pass `0x824951E0` → `li r3,0; blr`. The game itself returns 0 when bloom would have no effect (`0x82494EE0`), and both callers then skip bloom and its glow pass. |
| Unlock FPS | `0x822B0FAC` → `li r3,0` (no vblank wait). Same address as 60 FPS. Needs VSync off in Xenia. |
| Infinite Credits | `SpendCredits` `0x826E7DA8` (inventory credits at `+0x28`, inventory = player data `+0xBD0`). `bgt` at `0x826E7DC4` → `b 0x826E7DD8`, past both stores. Found with a credits scan + watchpoint (the watch caught the `iMsgSPCreditsSpent` message, sent from inside SpendCredits). |
| Infinite Nodes | Player `SetNodes` `0x825E3700` (vtable `0x820667F8`, slot `0x24C`; nodes at player `+0x42C`, getter slot `0x248`). Hook to a cave at `0x82B08920` that only stores when the new count is not lower. The other writes to `+0x42C` are constructors. |
| Unlimited Items | Use-consumable `0x826F36A8` applies the effects, then calls `SetStackCount` `0x826C2278(item, count − r10)` (count at item `+0x258`); `li r10,1` at `0x826F389C` → `li r10,0`. |

**HealthComponent layout:**
- flags byte `+0xC4` (bit 1 = can't die, bit 2 = dead);
- max health `+0xE4`, health `+0xE8`, health ratio `+0xEC`;
- stasis energy `+0xF0`, stasis max `+0xF4`.

Methods:
- `SetHealth` `0x8279DB80` (method slot `+0x20`)
- `ApplyDamage` `0x8278E978`
- `AddStasis` `0x82770700`
- `SpendStasis` `0x82770768`

Method tables:
- HealthComponent: `0x8209C720`
- DismemberableHealthComponent: `0x8209CC30`

**120 FPS** needs no patch. Xenia's frame limit setting also sets how often
the game's emulated display refreshes. So the 60 FPS patch plus Xenia360's
per-game **Frame limit = 120** gives 120 FPS. This needs Xenia360 0.1.3 or
later.

**Cave space used**: `0x82B08860`–`0x82B08933`. Run `x360patch caves` for the
current next free address.

### Still to do for Dead Space 2

| Wanted | Leads |
|---|---|
| Vignette | `vignetteTexture` is a generic material parameter (looked up by name in `0x8248B2E0`). Find the material/pass that samples it and skip it or bind a white texture. Not found yet. |
| FOV | Default 60° (`DEG_TO_RAD(60.f)`, `CMD_SetDefaultFOV`). Projection-settings blocks in .data at `0x82D43FA0`, `0x82D44380`, `0x82D44570`: `[flags=1, near 0.1, far 1024, fov 1.0472, aspect 1.7778]` (FOV at `+0xC`, aspect `+0x10`). They stay at 60° while aiming, so they're defaults/templates. The live gameplay FOV is elsewhere. A fuzzy scan of aim/release + watchpoint only reached per-frame render-view objects built by `0x8249EF60` (constructor `0x82487078`). Next: watch writes to `0x82D43FAC` during a level load to find the code that copies these settings into the camera, or find the camera component's update that interpolates FOV toward its target (the `CMD_SetFOV` message handlers). |

---

## 6. Troubleshooting

- **The patch doesn't apply**: check the log for the `Patcher: Applying` line,
  then the file name pattern and the `hash`. A different TU means a different
  hash and different addresses.
- **The game crashes at start**: an address is wrong (made on the disc image
  instead of the TU image?) or a cave branches badly. Re-check with
  `x360patch check` and read the disassembly.
- **The game crashes when the patched code runs**: the hook clobbered a live
  register or the stack. Recheck which registers are dead at the hook, and
  that the cave restores LR and the stack pointer.
- **The decompiler shows nonsense or stops early**: VMX128 instructions or data
  in code. Read the disassembly around it.
- **The watchpoint never fires**: the value may be written through its
  physical alias (`0xA0000000+`), or by the GPU or DMA. Scan again; the
  candidate may be a display copy rather than the real value.
