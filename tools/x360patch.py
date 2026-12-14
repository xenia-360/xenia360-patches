#!/usr/bin/env python3
"""x360patch: a small toolkit for making Xenia patches for Xbox 360 games.

It works on a game's decrypted, decompressed module image (the PE file the
Xbox loads, as dumped by Xenia360's `dump_image` test and, for title updates,
`tutool`). See WORKFLOW.md for the whole process.

  x360patch info     IMAGE                    sections, code range, free cave space
  x360patch elf      IMAGE OUT.elf            Ghidra/REA-ready ELF (function symbols, helpers fixed)
  x360patch strings  IMAGE REGEX [--refs]     find text in the image (and code that uses it)
  x360patch refs     IMAGE ADDR               code that builds ADDR with lis + addi/load/store
  x360patch callers  IMAGE ADDR               direct bl/b callers of a function
  x360patch func     IMAGE ADDR               the function (from .pdata) containing ADDR
  x360patch dis      IMAGE START [END]        disassemble (END defaults to START+0x40)
  x360patch asm      ADDR "ASM"               assemble at ADDR, print the be32 words
  x360patch patch    IMAGE --name N --desc D --at ADDR "ASM" [--at ...] [--save PATCHFILE]
                                              print a [[patch]] TOML block, checked; --save adds
                                              it (switched on) to a patch file, creating it if needed
  x360patch check    IMAGE PATCH.toml         validate a patch file against the image
  x360patch caves    IMAGE PATCH.toml         list code-cave space used by the file
  x360patch hash     IMAGE                    the module hash Xenia uses for patches (needs IMAGE.xex)

ASM is PowerPC with ';' or newlines between instructions; r3/f1/cr6 register
names are accepted, and labels work ("ble cr6, skip; ... skip: li r3, 0").
Branch targets are absolute addresses ("bl 0x8245e688").

Needs Python 3.11+, capstone, keystone-engine and xxhash (pip install capstone keystone-engine xxhash).
"""
import argparse
import os
import re
import struct
import sys

try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None

PATCH_NAME_RE = re.compile(r'^[A-Fa-f0-9]{8}.*\.patch\.toml$')   # Xenia's filename rule


# --------------------------------------------------------------------------- image
class Image:
    """A mapped Xbox 360 PE image (file offset == RVA)."""

    def __init__(self, path):
        d = open(path, 'rb').read()
        if d[:2] != b'MZ':
            sys.exit(f'{path}: not a PE image (dump it with Xenia360, see WORKFLOW.md)')
        pe = struct.unpack_from('<I', d, 0x3C)[0]
        if d[pe:pe + 4] != b'PE\0\0':
            sys.exit(f'{path}: no PE header')
        self.machine = struct.unpack_from('<H', d, pe + 4)[0]
        nsec = struct.unpack_from('<H', d, pe + 6)[0]
        optsz = struct.unpack_from('<H', d, pe + 20)[0]
        opt = pe + 24
        self.base = struct.unpack_from('<I', d, opt + 28)[0]
        self.sections = []
        for i in range(nsec):
            s = opt + optsz + 40 * i
            name = d[s:s + 8].rstrip(b'\0').decode('latin1')
            vsize, va = struct.unpack_from('<II', d, s + 8)
            flags = struct.unpack_from('<I', d, s + 36)[0]
            self.sections.append((name, self.base + va, self.base + va + vsize, flags))
        self.data = d
        code = [s for s in self.sections if s[3] & 0x20]
        if not code:
            sys.exit('no code section')
        self.text = (min(s[1] for s in code), max(s[2] for s in code))
        # Xenia marks whole XEX pages as code: 64 KB pages for modules loaded
        # in 0x80000000-0x8FFFFFFF, 4 KB above (xenia memory heaps). The code
        # range therefore runs to the next page boundary after .text, which
        # leaves zeroed space usable for code caves.
        page = 0x10000 if self.base < 0x90000000 else 0x1000
        end = (self.text[1] + page - 1) & ~(page - 1)
        nxt = [s[1] for s in self.sections if s[1] >= self.text[1]]
        self.code_end = min([end] + nxt)
        self.code_start = self.text[0] & ~(page - 1)
        self._funcs = None
        self._branches = None

    def w(self, a):
        return struct.unpack_from('>I', self.data, a - self.base)[0]

    def in_image(self, a):
        return 0 <= a - self.base < len(self.data)

    def cstr(self, a, maxlen=120):
        if not self.in_image(a):
            return None
        o = a - self.base
        e = self.data.find(b'\0', o, o + maxlen + 1)
        if e < 0:
            return None
        s = self.data[o:e]
        return s.decode('latin1') if s and all(32 <= c < 127 for c in s) else None

    def funcs(self):
        """Function (start, end) pairs from .pdata."""
        if self._funcs is None:
            out = []
            for name, lo, hi, _ in self.sections:
                if name == '.pdata':
                    for a in range(lo, hi - 7, 8):
                        st, x = struct.unpack_from('>II', self.data, a - self.base)
                        if st and self.text[0] <= st < self.text[1]:
                            out.append((st, st + ((x >> 8) & 0x3FFFFF) * 4))
            out.sort()
            self._funcs = out
        return self._funcs

    def func_of(self, a):
        import bisect
        fs = self.funcs()
        i = bisect.bisect_right(fs, (a, 0xFFFFFFFF)) - 1
        if i >= 0 and fs[i][0] <= a < fs[i][1]:
            return fs[i]
        return None

    def branches(self):
        """{target: [(site, is_call)]} for every direct b/bl in .text."""
        if self._branches is None:
            out = {}
            t0, t1 = self.text
            words = struct.unpack_from('>%dI' % ((t1 - t0) // 4), self.data, t0 - self.base)
            for i, v in enumerate(words):
                if v >> 26 == 18 and not v & 2:
                    li = v & 0x3FFFFFC
                    if li & 0x2000000:
                        li -= 0x4000000
                    site = t0 + 4 * i
                    out.setdefault((site + li) & 0xFFFFFFFF, []).append((site, bool(v & 1)))
            self._branches = out
        return self._branches

    def refs(self, target, window=48):
        """Sites that form `target` as lis rX,hi then addi/ori/load/store d(rX)."""
        t0, t1 = self.text
        words = struct.unpack_from('>%dI' % ((t1 - t0) // 4), self.data, t0 - self.base)
        hi_needed = ((target + 0x8000) >> 16) & 0xFFFF
        hits = []
        mem_ops = {32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 58, 62}
        for i, v in enumerate(words):
            if v >> 26 != 15 or (v >> 16) & 31 != 0:
                continue
            hi = v & 0xFFFF
            if hi not in (hi_needed, (target >> 16) & 0xFFFF):
                continue
            rd = (v >> 21) & 31
            for j in range(i + 1, min(i + window, len(words))):
                u = words[j]
                op = u >> 26
                ra = (u >> 16) & 31
                rt = (u >> 21) & 31
                lo = u & 0xFFFF
                if ra == rd and (op in mem_ops or op == 14):
                    d = lo - 0x10000 if lo & 0x8000 else lo
                    if ((hi << 16) + d) & 0xFFFFFFFF == target:
                        hits.append(t0 + 4 * j)
                elif op == 24 and rt == rd and ((hi << 16) | lo) == target:      # ori rA,rS,lo
                    hits.append(t0 + 4 * j)
                # stop once rd is overwritten (stores and branches don't write it)
                if op in (36, 37, 38, 39, 44, 45, 52, 53, 54, 55, 62, 10, 11, 16, 18, 19):
                    continue
                dest = ra if 24 <= op <= 29 else rt
                if dest == rd:
                    break
        return sorted(set(hits))


# --------------------------------------------------------------------------- asm / dis
def _cs():
    import capstone
    return capstone.Cs(capstone.CS_ARCH_PPC, capstone.CS_MODE_32 | capstone.CS_MODE_BIG_ENDIAN)


def dis_word(md, word, addr):
    ins = next(md.disasm(word.to_bytes(4, 'big'), addr), None)
    return f'{ins.mnemonic} {ins.op_str}'.strip() if ins else f'.long 0x{word:08x}'


def assemble(addr, text):
    from keystone import Ks, KS_ARCH_PPC, KS_MODE_PPC32, KS_MODE_BIG_ENDIAN
    src = text.replace(';', '\n')
    # keystone wants plain register numbers: r3 -> 3, f1 -> 1, cr6 -> 6
    src = re.sub(r'\b(?:r|f|cr)(\d{1,2})\b', r'\1', src)
    enc, _ = Ks(KS_ARCH_PPC, KS_MODE_PPC32 | KS_MODE_BIG_ENDIAN).asm(src, addr=addr)
    b = bytes(enc)
    return [struct.unpack_from('>I', b, i)[0] for i in range(0, len(b), 4)]


# --------------------------------------------------------------------------- ELF
def save_restore_helpers(img):
    """Address ranges of the compiler's register save/restore helpers."""
    pats = [  # first instruction, instruction count incl. the final blr (+ extra)
        (0xF9C1FF68, 18 + 2),   # std r14,-0x98(r1) ... stw r12,-8(r1); blr   (__savegprlr)
        (0xE9C1FF68, 18 + 3),   # ld  r14,-0x98(r1) ... lwz r12; mtlr; blr  (__restgprlr)
        (0xD9CCFF70, 18 + 1),   # stfd f14,-0x90(r12) ... blr               (__savefpr)
        (0xC9CCFF70, 18 + 1),   # lfd  f14,-0x90(r12) ... blr               (__restfpr)
    ]
    t0, t1 = img.text
    words = struct.unpack_from('>%dI' % ((t1 - t0) // 4), img.data, t0 - img.base)
    found = []
    # VMX save/restore helpers: runs of `li r11|r12, imm` + VMX128 load/store
    # (opcode 4) pairs ending in blr.
    i = 0
    while i < len(words) - 2:
        if (words[i] >> 16) in (0x3960, 0x3980) and words[i + 1] >> 26 == 4:
            j = i
            while j + 1 < len(words) and (words[j] >> 16) in (0x3960, 0x3980) and words[j + 1] >> 26 == 4:
                j += 2
            if j - i >= 8 and words[j] == 0x4E800020:
                found.append((t0 + 4 * i, t0 + 4 * (j + 1), 0x34560000))   # tag: VMX helper
                i = j + 1
                continue
        i += 1
    for first, n in pats:
        for i, v in enumerate(words):
            if v == first and i + n <= len(words) and words[i + n - 1] == 0x4E800020:
                found.append((t0 + 4 * i, t0 + 4 * (i + n), first))
                break
    return found


def elf_is_current(path):
    """False for a decompiler file made before the section-layout fix
    (overlapping or misaligned LOAD segments), so callers rebuild it."""
    try:
        with open(path, 'rb') as f:
            h = f.read(64)
            phoff, = struct.unpack_from('>Q', h, 32)
            n, = struct.unpack_from('>H', h, 56)
            f.seek(phoff)
            ph = [struct.unpack('>IIQQQQQQ', f.read(56)) for _ in range(n)]
    except (OSError, struct.error):
        return False
    loads = sorted((p[3], p[3] + p[6], p[2], p[7]) for p in ph if p[0] == 1)
    if any(off % al != lo % al for lo, hi, off, al in loads if al > 1):
        return False
    return all(a[1] <= b[0] for a, b in zip(loads, loads[1:]))


def build_elf(img, out_path):
    data = bytearray(img.data)
    helpers = save_restore_helpers(img)
    saves = [(a, b) for a, b, f in helpers if f in (0xF9C1FF68, 0xD9CCFF70, 0xC9CCFF70, 0x34560000)]
    rest_gpr = [(a, b) for a, b, f in helpers if f == 0xE9C1FF68]
    patched = 0
    t0, t1 = img.text
    for a in range(t0, t1, 4):
        v = struct.unpack_from('>I', data, a - img.base)[0]
        if v >> 26 != 18 or v & 2:
            continue
        li = v & 0x3FFFFFC
        if li & 0x2000000:
            li -= 0x4000000
        t = (a + li) & 0xFFFFFFFF
        if v & 1 and any(lo <= t < hi for lo, hi in saves):
            struct.pack_into('>I', data, a - img.base, 0x60000000); patched += 1          # nop
        elif not v & 1 and any(lo <= t < hi for lo, hi in rest_gpr):
            struct.pack_into('>I', data, a - img.base, 0x4E800020); patched += 1          # blr
    # Every section at its exact address. Rounding starts down to 4 KB made
    # 512-byte-aligned sections (.pdata, BINK, ...) overlap the one before,
    # and Ghidra then loads one of them as an overlay space where plain
    # addresses do not resolve.
    keep = sorted((s for s in img.sections if s[2] > s[1]), key=lambda s: s[1])
    funcs = img.funcs()
    strtab = bytearray(b'\0')
    syms = [b'\0' * 24]
    for st, n in funcs:
        off = len(strtab)
        strtab += b'fn_%08X\0' % st
        syms.append((off, st, n))
    names = [s[0] for s in keep] + ['.symtab', '.strtab', '.shstrtab']
    shstr = b'\0' + b''.join(n.encode() + b'\0' for n in names)
    EH, PH, SH = 64, 56, 64
    nph, nsh = len(keep), len(keep) + 4
    off = EH + PH * nph
    phs, shs, blobs = [], [], []
    for name, lo, hi, flags in keep:
        off += (lo - off) % 0x1000                   # file offset congruent to the address (p_align)
        size = hi - lo
        pf = 5 if flags & 0x20 else (6 if flags & 0x80000000 else 4)
        phs.append(struct.pack('>IIQQQQQQ', 1, pf, off, lo, lo, size, size, 0x1000))
        shs.append((name, 1, 6 if flags & 0x20 else (3 if flags & 0x80000000 else 2), lo, off, size, 0, 0, 16, 0))
        blobs.append((off, bytes(data[lo - img.base:hi - img.base])))
        off += size

    def shndx(a):
        return next((1 + i for i, s in enumerate(keep) if s[1] <= a < s[2]), 0xFFF1)
    symblob = syms[0] + b''.join(struct.pack('>IBBHQQ', o, 0x12, 0, shndx(st), st, n) for o, st, n in syms[1:])
    sym_off = (off + 7) & ~7
    str_off = sym_off + len(symblob)
    shstr_off = str_off + len(strtab)
    sh_off = (shstr_off + len(shstr) + 7) & ~7
    shs.append(('.symtab', 2, 0, 0, sym_off, len(symblob), nsh - 2, 1, 8, 24))
    shs.append(('.strtab', 3, 0, 0, str_off, len(strtab), 0, 0, 1, 0))
    shs.append(('.shstrtab', 3, 0, 0, shstr_off, len(shstr), 0, 0, 1, 0))
    out = bytearray(b'\x7fELF' + bytes([2, 2, 1, 0]) + b'\0' * 8)
    # ELF64 big-endian PPC64, e_flags 2 (ELFv2: what REA's Ghidra lane accepts)
    out += struct.pack('>HHIQQQIHHHHHH', 2, 21, 1, img.text[0], EH, sh_off, 2, EH, PH, nph, SH, nsh, nsh - 1)
    for p in phs:
        out += p
    for o, b in blobs:
        out += b'\0' * (o - len(out))
        out += b
    out += b'\0' * (sym_off - len(out))
    out += symblob + strtab + shstr
    out += b'\0' * (sh_off - len(out))
    out += b'\0' * SH

    def name_off(n):
        return shstr.index(b'\0' + n.encode() + b'\0') + 1
    for n, typ, fl, addr, o, size, link, info, al, ent in shs:
        out += struct.pack('>IIQQQQIIQQ', name_off(n), typ, fl, addr, o, size, link, info, al, ent)
    tmp = out_path + '.tmp'
    open(tmp, 'wb').write(out)
    os.replace(tmp, out_path)                       # atomic: REA may be reading the old one
    print(f'wrote {out_path}: {len(funcs)} functions, {patched} helper calls neutralized')
    for a, b, f in helpers:
        print(f'  helper 0x{a:08x}-0x{b:08x}')
    print('Open it in Ghidra/REA (PowerPC BE 64). The helper edit is for analysis only.')


# --------------------------------------------------------------------------- TOML
def load_patch_file(path):
    if tomllib is None:
        sys.exit('Python 3.11+ needed (tomllib)')
    return tomllib.load(open(path, 'rb'))


def used_caves(img, doc):
    """(address, patch name) of every be32 write past the end of .text."""
    out = []
    for p in doc.get('patch', []):
        for e in p.get('be32', []):
            if e['address'] >= img.text[1]:
                out.append((e['address'], p['name']))
    return sorted(out)


def next_cave(img, doc):
    used = used_caves(img, doc)
    start = max([a + 4 for a, _ in used] + [img.text[1]])
    return (start + 15) & ~15


def toml_block(name, desc, author, entries, comments, enabled):
    L = ['[[patch]]', f'    name = "{name}"', f'    desc = "{desc}"', f'    author = "{author}"',
         f'    is_enabled = {"true" if enabled else "false"}', '']
    for c in comments:
        L.append(f'    # {c}')
    for a, v in entries:
        L += ['    [[patch.be32]]', f'        address = 0x{a:08x}', f'        value = 0x{v:08x}']
    return '\n'.join(L) + '\n'


# --------------------------------------------------------------------------- module hash
def module_hash(xex, image):
    """The 'Module Hash' Xenia logs and matches patch files against.

    Xenia (kernel/user_module.cc CalculateHash) hashes the code pages with
    XXH3-64 after loading, and loading rewrites every kernel import thunk to
    `sc 2; blr; nop; nop` (cpu/xex_module.cc SetupLibraryImports). `xex` must
    be the header that matches `image` (the updated header for a title
    update, as `x360dump` writes it).
    """
    import xxhash

    def be32(b, o):
        return struct.unpack_from('>I', b, o)[0]

    def opt(key):
        for i in range(be32(xex, 0x14)):
            if be32(xex, 0x18 + i * 8) == key:
                return be32(xex, 0x1C + i * 8)
        return None
    sec = be32(xex, 0x10)
    load = be32(xex, sec + 0x110)
    count = be32(xex, sec + 0x180)
    infos = [be32(xex, sec + 0x184 + 24 * i) & 0xF for i in range(count)]
    code = [i for i, v in enumerate(infos) if v == 1]
    if not code:
        raise ValueError('no code pages in the XEX header')
    page = 0x10000 if load < 0x90000000 else 0x1000
    img = bytearray(image)
    o = opt(0x103FF)
    if o:
        p = o + 0xC + be32(xex, o + 4)
        end = o + be32(xex, o)
        while p < end:
            size = be32(xex, p)
            n = struct.unpack_from('>H', xex, p + 0x26)[0]
            for k in range(n):
                off = be32(xex, p + 0x28 + 4 * k) - load
                if 0 <= off <= len(img) - 16 and be32(img, off) >> 24 == 1:
                    struct.pack_into('>4I', img, off, 0x44000042, 0x4E800020, 0x60000000, 0x60000000)
            if size == 0:
                break
            p += size
    return xxhash.xxh3_64(bytes(img[code[0] * page:(code[-1] + 1) * page])).hexdigest().upper()


# --------------------------------------------------------------------------- commands
def cmd_hash(a):
    xex_path = a.image + '.xex'
    if not os.path.exists(xex_path):
        sys.exit(f'{xex_path} missing: unpack the game with x360dump')
    print(module_hash(open(xex_path, 'rb').read(), open(a.image, 'rb').read()))


def cmd_info(a):
    img = Image(a.image)
    print(f'base 0x{img.base:08x}  machine 0x{img.machine:04x}  functions {len(img.funcs())}')
    for name, lo, hi, fl in img.sections:
        print(f'  {name:10} 0x{lo:08x}-0x{hi:08x}  flags 0x{fl:08x}{"  code" if fl & 0x20 else ""}')
    print(f'Xenia code range 0x{img.code_start:08x}-0x{img.code_end:08x}')
    print(f'free cave space  0x{img.text[1]:08x}-0x{img.code_end:08x} ({img.code_end - img.text[1]} bytes)')


def cmd_elf(a):
    build_elf(Image(a.image), a.out)


def cmd_strings(a):
    img = Image(a.image)
    rx = re.compile(a.regex.encode())
    seen = set()
    for m in re.finditer(rb'[\x20-\x7e]{4,}', img.data):
        s = m.group()
        if not rx.search(s) or s in seen:
            continue
        seen.add(s)
        addr = img.base + m.start()
        line = f'0x{addr:08x}  {s.decode()[:100]}'
        if a.refs:
            r = img.refs(addr)
            line += '   refs: ' + ' '.join(f'0x{x:08x}' for x in r[:6])
        print(line)


def cmd_refs(a):
    img = Image(a.image)
    t = int(a.addr, 16)
    for x in img.refs(t):
        f = img.func_of(x)
        print(f'0x{x:08x}  in fn 0x{f[0]:08x}' if f else f'0x{x:08x}')
    # data pointers to it (vtables, tables)
    pat = struct.pack('>I', t)
    i = img.data.find(pat)
    while i != -1:
        if i % 4 == 0:
            print(f'data pointer at 0x{img.base + i:08x}')
        i = img.data.find(pat, i + 1)


def cmd_callers(a):
    img = Image(a.image)
    for site, call in img.branches().get(int(a.addr, 16), []):
        f = img.func_of(site)
        print(f'0x{site:08x} {"bl" if call else "b "}' + (f'  in fn 0x{f[0]:08x}' if f else ''))


def cmd_func(a):
    img = Image(a.image)
    f = img.func_of(int(a.addr, 16))
    if not f:
        sys.exit('not inside a .pdata function (leaf/thunk code: read the disassembly)')
    n = len(img.branches().get(f[0], []))
    print(f'fn 0x{f[0]:08x}-0x{f[1]:08x} size 0x{f[1] - f[0]:x}  direct callers {n}')


def cmd_dis(a):
    img = Image(a.image)
    st = int(a.start, 16)
    en = int(a.end, 16) if a.end else st + 0x40
    md = _cs()
    for x in range(st, en, 4):
        v = img.w(x)
        print(f'  {x:08x}: {v:08x}  {dis_word(md, v, x)}')


def cmd_asm(a):
    at = int(a.addr, 16)
    md = _cs()
    for i, v in enumerate(assemble(at, a.asm)):
        print(f'0x{at + 4 * i:08x} = 0x{v:08x}   {dis_word(md, v, at + 4 * i)}')


def cmd_patch(a):
    img = Image(a.image)
    md = _cs()
    entries, comments = [], list(a.comment or [])
    for addr_s, text in a.at:
        at = int(addr_s, 16)
        words = assemble(at, text)
        for i, v in enumerate(words):
            x = at + 4 * i
            if not (img.code_start <= x < img.code_end):
                sys.exit(f'0x{x:08x} is outside the code range 0x{img.code_start:08x}-0x{img.code_end:08x}')
            old = img.w(x)
            print(f'# 0x{x:08x}: {dis_word(md, old, x):32} -> {dis_word(md, v, x)}', file=sys.stderr)
            entries.append((x, v))
    seen = set()
    for x, _ in entries:
        if x in seen:
            sys.exit(f'0x{x:08x} written twice')
        seen.add(x)
    block = toml_block(a.name, a.desc, a.author, entries, comments, a.enabled or bool(a.save))
    print(block)
    if a.save:
        import patchfile
        pf = patchfile.PatchFile(a.save)
        if not pf.exists:
            if not (a.title and a.title_id and a.hash):
                sys.exit('--save on a new file needs --title, --title-id and --hash')
            pf.header = patchfile.header_text(a.title, a.title_id, a.hash)
        pf.upsert(block)
        pf.save()
        print(f'saved "{a.name}" to {a.save} (switched on for testing)', file=sys.stderr)


def cmd_check(a):
    img = Image(a.image)
    md = _cs()
    path = a.patch
    ok = True
    if not PATCH_NAME_RE.match(os.path.basename(path)):
        print(f'ERROR file name must match {PATCH_NAME_RE.pattern} (Xenia ignores it otherwise)'); ok = False
    doc = load_patch_file(path)
    for k in ('title_name', 'title_id', 'hash'):
        if k not in doc:
            print(f'ERROR missing {k}'); ok = False
    if not os.path.basename(path).upper().startswith(str(doc.get('title_id', '')).upper()):
        print('ERROR file name must start with the title_id'); ok = False
    owner = {}
    for p in doc.get('patch', []):
        for k in ('name', 'desc', 'author', 'is_enabled'):
            if k not in p:
                print(f'ERROR patch {p.get("name")!r}: missing {k}'); ok = False
        print(f'== {p.get("name")}  (enabled={p.get("is_enabled")})')
        for kind, entries in p.items():
            if not isinstance(entries, list):
                continue
            for e in entries:
                x = e['address']
                if not img.in_image(x):
                    print(f'  ERROR 0x{x:08x} is outside the image'); ok = False
                    continue
                if x in owner and owner[x] != p['name']:
                    print(f'  WARN 0x{x:08x} also written by {owner[x]!r} (only one may be enabled)')
                owner[x] = p['name']
                if kind == 'be32' and img.code_start <= x < img.code_end:
                    v = e['value']
                    print(f'  0x{x:08x}: {dis_word(md, img.w(x), x):30} -> {dis_word(md, v, x)}')
                else:
                    print(f'  0x{x:08x}: {kind} = {e["value"]!r}')
    print('OK' if ok else 'PROBLEMS FOUND')
    sys.exit(0 if ok else 1)


def cmd_caves(a):
    img = Image(a.image)
    doc = load_patch_file(a.patch)
    for x, name in used_caves(img, doc):
        print(f'0x{x:08x}  {name}')
    print(f'next free cave: 0x{next_cave(img, doc):08x} (code range ends 0x{img.code_end:08x})')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest='cmd', required=True)
    p = sp.add_parser('info'); p.add_argument('image'); p.set_defaults(f=cmd_info)
    p = sp.add_parser('elf'); p.add_argument('image'); p.add_argument('out'); p.set_defaults(f=cmd_elf)
    p = sp.add_parser('strings'); p.add_argument('image'); p.add_argument('regex'); p.add_argument('--refs', action='store_true'); p.set_defaults(f=cmd_strings)
    p = sp.add_parser('refs'); p.add_argument('image'); p.add_argument('addr'); p.set_defaults(f=cmd_refs)
    p = sp.add_parser('callers'); p.add_argument('image'); p.add_argument('addr'); p.set_defaults(f=cmd_callers)
    p = sp.add_parser('func'); p.add_argument('image'); p.add_argument('addr'); p.set_defaults(f=cmd_func)
    p = sp.add_parser('dis'); p.add_argument('image'); p.add_argument('start'); p.add_argument('end', nargs='?'); p.set_defaults(f=cmd_dis)
    p = sp.add_parser('asm'); p.add_argument('addr'); p.add_argument('asm'); p.set_defaults(f=cmd_asm)
    p = sp.add_parser('patch'); p.add_argument('image')
    p.add_argument('--name', required=True); p.add_argument('--desc', required=True)
    p.add_argument('--author', default='Xenia360'); p.add_argument('--enabled', action='store_true')
    p.add_argument('--at', nargs=2, action='append', metavar=('ADDR', 'ASM'), required=True)
    p.add_argument('--comment', action='append', help='comment line explaining the evidence (repeatable)')
    p.add_argument('--save', help='add the patch to this patch file (replaces one with the same name)')
    p.add_argument('--title'); p.add_argument('--title-id'); p.add_argument('--hash')
    p.set_defaults(f=cmd_patch)
    p = sp.add_parser('check'); p.add_argument('image'); p.add_argument('patch'); p.set_defaults(f=cmd_check)
    p = sp.add_parser('caves'); p.add_argument('image'); p.add_argument('patch'); p.set_defaults(f=cmd_caves)
    p = sp.add_parser('hash'); p.add_argument('image'); p.set_defaults(f=cmd_hash)
    a = ap.parse_args()
    a.f(a)


if __name__ == '__main__':
    main()
