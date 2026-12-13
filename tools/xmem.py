#!/usr/bin/env python3
"""xmem: look at a running Xenia's guest memory (Linux only).

  xmem.py scan new VALUE        find every big-endian u32/f32/u16 equal to VALUE
  xmem.py scan next VALUE       keep the candidates that now equal VALUE
  xmem.py scan show [N]         print candidates with their current values
  xmem.py peek GUEST [LEN]      hex dump guest memory
  xmem.py watch GUEST[,GUEST..] [--seconds S]
                                hardware write-watchpoint: report the first write
  xmem.py clear                 clear debug registers on every Xenia thread

Options: --pid PID (default: the one process that maps xenia_memory).

SAFETY (read WORKFLOW.md):
- scan / peek only READ /proc/PID/mem. They never write to the game.
- watch ATTACHES A DEBUGGER (ptrace) to Xenia. While attached, every signal
  Xenia uses passes through it and the game slows down (a long attach once
  dropped a game to 4 FPS). Ask the player first, keep it short (the limit
  here is 15 s), and run `clear` if anything is interrupted.
- Guest address G is host 0x100000000 + G (physical aliases at 0xA0000000+
  are at host 0x200000000 + (G & 0x1FFFFFFF)).
"""
import argparse
import array
import ctypes
import json
import os
import pickle
import signal
import struct
import sys
import time

HOST = 0x100000000
PHYS = 0x200000000
STATE_DIR = os.path.join(os.environ.get('XDG_CACHE_HOME', os.path.expanduser('~/.cache')), 'x360patch')
MAX_WATCH = 15.0


def find_pid(given):
    if given:
        return given
    pids = []
    for d in os.listdir('/proc'):
        if d.isdigit():
            try:
                if 'xenia_memory' in open(f'/proc/{d}/maps').read():
                    pids.append(int(d))
            except OSError:
                pass
    if len(pids) != 1:
        sys.exit(f'found {len(pids)} Xenia processes {pids}; pass --pid')
    return pids[0]


def regions(pid):
    out = []
    for line in open(f'/proc/{pid}/maps'):
        parts = line.split()
        if len(parts) < 6 or 'xenia_memory' not in parts[5] or not parts[1].startswith('rw'):
            continue
        lo, hi = (int(x, 16) for x in parts[0].split('-'))
        if 0x1A0000000 <= lo < PHYS:        # physical aliases: covered by the 0x200000000 view
            continue
        out.append((lo, hi))
    return out


def host_of(g):
    return HOST + g if g < 0xA0000000 else PHYS + (g & 0x1FFFFFFF)


def guest_of(h):
    return h - HOST if h < PHYS else h - PHYS + 0xA0000000


def encodings(value):
    v = float(value)
    out = {'f32': struct.pack('>f', v)}
    if v.is_integer() and 0 <= v < 2 ** 32:
        out['u32'] = struct.pack('>I', int(v))
        if v < 65536:
            out['u16'] = struct.pack('>H', int(v))
    return out


def state_path(pid):
    os.makedirs(STATE_DIR, exist_ok=True)
    return os.path.join(STATE_DIR, f'scan-{pid}.pkl')


def scan_new(pid, value):
    enc = encodings(value)
    cands = {k: array.array('Q') for k in enc}
    with open(f'/proc/{pid}/mem', 'rb', buffering=0) as f:
        for lo, hi in regions(pid):
            pos = lo
            while pos < hi:
                n = min(64 << 20, hi - pos)
                try:
                    f.seek(pos)
                    buf = f.read(n)
                except OSError:
                    pos += n
                    continue
                for kind, pat in enc.items():
                    i = buf.find(pat)
                    while i != -1:
                        if i % len(pat) == 0:
                            cands[kind].append(pos + i)
                        i = buf.find(pat, i + 1)
                pos += n
    pickle.dump(cands, open(state_path(pid), 'wb'))
    print('candidates:', {k: len(v) for k, v in cands.items()})


def scan_next(pid, value):
    enc = encodings(value)
    cands = pickle.load(open(state_path(pid), 'rb'))
    out = {}
    with open(f'/proc/{pid}/mem', 'rb', buffering=0) as f:
        for kind, addrs in cands.items():
            keep = array.array('Q')
            pat = enc.get(kind)
            if pat:
                for a in addrs:
                    try:
                        f.seek(a)
                        if f.read(len(pat)) == pat:
                            keep.append(a)
                    except OSError:
                        pass
            out[kind] = keep
    pickle.dump(out, open(state_path(pid), 'wb'))
    print('candidates:', {k: len(v) for k, v in out.items()})


def scan_show(pid, n):
    cands = pickle.load(open(state_path(pid), 'rb'))
    fmt = {'u32': ('>I', 4), 'f32': ('>f', 4), 'u16': ('>H', 2)}
    with open(f'/proc/{pid}/mem', 'rb', buffering=0) as f:
        for kind, addrs in cands.items():
            for a in list(addrs)[:n]:
                f.seek(a)
                val = struct.unpack(fmt[kind][0], f.read(fmt[kind][1]))[0]
                print(f'{kind} guest {guest_of(a):08X}  value {val}')


def peek(pid, g, n):
    with open(f'/proc/{pid}/mem', 'rb', buffering=0) as f:
        f.seek(host_of(g))
        b = f.read(n)
    for i in range(0, len(b), 16):
        print(f'{g + i:08X}  ' + ' '.join(f'{x:02x}' for x in b[i:i + 16]))


# ---------------------------------------------------------------- ptrace
libc = ctypes.CDLL(None, use_errno=True)
libc.ptrace.restype = ctypes.c_long
libc.ptrace.argtypes = [ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
SEIZE, INTERRUPT, CONT, DETACH, PEEKUSER, POKEUSER, GETREGS = 0x4206, 0x4207, 7, 17, 3, 6, 12
DBG = 848            # offsetof(struct user, u_debugreg) on x86-64
WALL = 0x40000000


class Regs(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in (
        'r15 r14 r13 r12 rbp rbx r11 r10 r9 r8 rax rcx rdx rsi rdi orig_rax rip cs eflags rsp ss '
        'fs_base gs_base ds es fs gs').split()]


def pt(req, tid, addr=0, data=0):
    r = libc.ptrace(req, tid, ctypes.c_void_p(addr), ctypes.c_void_p(data))
    if r == -1 and ctypes.get_errno():
        raise OSError(ctypes.get_errno(), f'ptrace {req} {tid}')
    return r


def wait_stop(tid, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        p, st = os.waitpid(tid, WALL | os.WNOHANG)
        if p:
            return st
        time.sleep(0.001)
    return None


class Stop(Exception):
    pass


def _stop(*_):
    raise Stop()


def watch(pid, guests, seconds, out):
    seconds = min(seconds, MAX_WATCH)
    # Xenia's JIT reaches every guest address through membase + G, including
    # the 0xA0000000+ physical heaps, so watch that view (not the 0x200000000
    # physical alias the scanner reads).
    addrs = [HOST + g for g in guests][:4]
    dr7 = 0
    for i in range(len(addrs)):
        dr7 |= (1 << (2 * i)) | (0b01 << (16 + 4 * i)) | (0b11 << (18 + 4 * i))   # write, 4 bytes
    traced, pending = [], {}
    result = {'guests': [hex(g) for g in guests], 'hit': False}
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        for t in sorted(int(x) for x in os.listdir(f'/proc/{pid}/task')):
            try:
                pt(SEIZE, t)
                traced.append(t)
            except OSError:
                pass
        for t in traced:
            pt(INTERRUPT, t)
            st = wait_stop(t)
            if st is not None and os.WIFSTOPPED(st) and (st >> 16) == 0 and os.WSTOPSIG(st) != signal.SIGTRAP:
                pending[t] = os.WSTOPSIG(st)
            for i, a in enumerate(addrs):
                pt(POKEUSER, t, DBG + i * 8, a)
            pt(POKEUSER, t, DBG + 7 * 8, dr7)
            pt(CONT, t, 0, pending.pop(t, 0))
        print(f'armed on {len(traced)} threads for {seconds}s - do the action in the game now', flush=True)
        signal.signal(signal.SIGALRM, _stop)
        signal.setitimer(signal.ITIMER_REAL, seconds)
        while True:
            p, st = os.waitpid(-1, WALL)          # blocking: never busy-poll a traced emulator
            if not os.WIFSTOPPED(st):
                continue
            sig, ev = os.WSTOPSIG(st), st >> 16
            if ev:
                pt(CONT, p, 0, 0)
                continue
            if sig == signal.SIGTRAP and pt(PEEKUSER, p, DBG + 6 * 8) & 0xF:
                regs = Regs()
                pt(GETREGS, p, 0, ctypes.addressof(regs))
                r = {n: getattr(regs, n) for n, _ in Regs._fields_}
                result.update(hit=True, tid=p, regs={k: hex(v) for k, v in r.items()})
                # Xenia's x64 JIT keeps the guest PPC context in a register;
                # find it (r[1]-style layout: +8 holds the membase 0x100000000).
                ctxs = {}
                with open(f'/proc/{pid}/mem', 'rb', buffering=0) as f:
                    for name in ('rsi', 'rdi', 'rbx', 'rbp', 'r12', 'r13', 'r14', 'r15'):
                        if not 0x10000 <= r[name] < 0x7FFFFFFFFFFF:
                            continue
                        try:
                            f.seek(r[name])
                            blob = f.read(0x140)
                        except OSError:
                            continue
                        if len(blob) == 0x140 and struct.unpack_from('<Q', blob, 8)[0] == HOST:
                            gpr = struct.unpack_from('<32Q', blob, 0x10)
                            ctr, lr = struct.unpack_from('<2Q', blob, 0x110)
                            ctxs[name] = {'r': [hex(x) for x in gpr], 'ctr': hex(ctr), 'lr': hex(lr)}
                result['guest_contexts'] = ctxs
                pt(POKEUSER, p, DBG + 6 * 8, 0)
                pt(CONT, p, 0, 0)
                break
            pt(CONT, p, 0, sig)
    except (Stop, ChildProcessError):
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        for t in traced:
            try:
                pt(INTERRUPT, t)
                st = wait_stop(t)
                sig = 0
                if st is not None and os.WIFSTOPPED(st) and (st >> 16) == 0 and os.WSTOPSIG(st) != signal.SIGTRAP:
                    sig = os.WSTOPSIG(st)
                pt(POKEUSER, t, DBG + 7 * 8, 0)
                pt(DETACH, t, 0, sig)
            except OSError:
                pass
        json.dump(result, open(out, 'w'), indent=1)
        print(f'detached; hit = {result["hit"]}; details in {out}', flush=True)
        if result['hit']:
            print('The guest LR in guest_contexts points just after the call that led to the write:\n'
                  'disassemble around it with x360patch dis to find the writing instruction.')


def clear(pid):
    ok = 0
    for t in sorted(int(x) for x in os.listdir(f'/proc/{pid}/task')):
        if libc.ptrace(SEIZE, t, None, None) == -1:
            continue
        libc.ptrace(INTERRUPT, t, None, None)
        st = wait_stop(t, 1.0)
        sig = 0
        if st is not None and os.WIFSTOPPED(st) and (st >> 16) == 0 and os.WSTOPSIG(st) != signal.SIGTRAP:
            sig = os.WSTOPSIG(st)
        for i in (7, 0, 1, 2, 3):
            libc.ptrace(POKEUSER, t, ctypes.c_void_p(DBG + i * 8), ctypes.c_void_p(0))
        libc.ptrace(DETACH, t, None, ctypes.c_void_p(sig))
        ok += 1
    print('cleared debug registers on', ok, 'threads')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--pid', type=int)
    sp = ap.add_subparsers(dest='cmd', required=True)
    s = sp.add_parser('scan')
    s.add_argument('mode', choices=['new', 'next', 'show'])
    s.add_argument('value', nargs='?')
    p = sp.add_parser('peek'); p.add_argument('guest'); p.add_argument('length', nargs='?', type=lambda s: int(s, 0), default=64)
    w = sp.add_parser('watch'); w.add_argument('guests'); w.add_argument('--seconds', type=float, default=10.0)
    w.add_argument('--out', default=os.path.join(STATE_DIR, 'watch.json'))
    sp.add_parser('clear')
    a = ap.parse_args()
    if sys.platform != 'linux':
        sys.exit('xmem works on Linux only')
    pid = find_pid(a.pid)
    if a.cmd == 'scan':
        if a.mode == 'new':
            scan_new(pid, a.value)
        elif a.mode == 'next':
            scan_next(pid, a.value)
        else:
            scan_show(pid, int(a.value or 40))
    elif a.cmd == 'peek':
        peek(pid, int(a.guest, 16), a.length)
    elif a.cmd == 'watch':
        os.makedirs(STATE_DIR, exist_ok=True)
        watch(pid, [int(x, 16) for x in a.guests.split(',')], a.seconds, a.out)
    elif a.cmd == 'clear':
        clear(pid)


if __name__ == '__main__':
    main()
