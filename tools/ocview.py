#!/usr/bin/env python3
"""Readable live view of an `opencode run --format json` stream.

    opencode run --format json ... | python ocview.py [--log FILE]

Prints every step the AI takes: its thinking, each tool call with the input
and a short result, its messages, errors and token use. While nothing new has
arrived it keeps a ticking "working" line, so you can always tell it is alive.
--log also saves the raw events to FILE.
"""
import json
import os
import queue
import sys
import threading
import time

if os.name == 'nt':
    os.system('')                                # turn on ANSI colours in the Windows console
TTY = sys.stdout.isatty()


def c(code, s):
    return f'\033[{code}m{s}\033[0m' if TTY else s


DIM, ITAL, RED, GREEN, YELLOW, CYAN, BOLD = '2', '2;3', '31', '32', '33', '36', '1'
RESULT_LINES = 12                                # tool output lines shown
INPUT_CHARS = 400


def clock(sec):
    sec = int(sec)
    return f'{sec // 60}m{sec % 60:02d}s' if sec >= 60 else f'{sec}s'


def short(s, n):
    s = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False)
    return s if len(s) <= n else s[:n] + f'… ({len(s) - n} more chars)'


def tool_input(name, inp):
    if not isinstance(inp, dict):
        return short(inp, INPUT_CHARS)
    if name == 'bash' and 'command' in inp:
        return '$ ' + short(inp['command'], INPUT_CHARS)
    for k in ('filePath', 'path', 'pattern', 'url'):
        if k in inp and len(inp) <= 3:
            return short(' '.join(f'{v}' for v in inp.values()), INPUT_CHARS)
    return short(json.dumps(inp, ensure_ascii=False), INPUT_CHARS)


def text_of(v):
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return '\n'.join(text_of(x) for x in v)
    if isinstance(v, dict):
        if 'text' in v:
            return text_of(v['text'])
        if 'message' in v:
            return text_of(v['message'])
    return '' if v is None else json.dumps(v, ensure_ascii=False)


class View:
    def __init__(self):
        self.start = self.last = time.time()
        self.steps = self.tools = self.errors = 0
        self.status = False

    def clear_status(self):
        if self.status:
            sys.stdout.write('\r\033[K')
            self.status = False

    def out(self, s=''):
        self.clear_status()
        print(s, flush=True)
        self.last = time.time()

    def tick(self):
        if not TTY:
            return
        idle = time.time() - self.last
        if idle < 4:
            return
        sys.stdout.write('\r\033[K' + c(DIM, f'  … working: {clock(idle)} since the last update '
                                              f'(thinking or running a tool), {clock(time.time() - self.start)} in all'))
        sys.stdout.flush()
        self.status = True

    def event(self, ev):
        t = ev.get('type')
        part = ev.get('part') or {}
        if t == 'step_start':
            self.steps += 1
            self.out(c(DIM, f'── step {self.steps} ── {time.strftime("%H:%M:%S")}'))
        elif t == 'reasoning':
            txt = text_of(part.get('text')).strip()
            if txt:
                self.out(c(ITAL, 'Thinking: ' + txt))
        elif t == 'text':
            txt = text_of(part.get('text')).strip()
            if txt:
                self.out(c(BOLD, 'AI: ') + txt)
        elif t == 'tool_use':
            self.tools += 1
            name = part.get('tool', '?')
            st = part.get('state') or {}
            tm = st.get('time') or {}
            took = ''
            if isinstance(tm.get('start'), (int, float)) and isinstance(tm.get('end'), (int, float)):
                took = c(DIM, f'  ({clock((tm["end"] - tm["start"]) / 1000)})')
            self.out(c(CYAN, f'▶ {name}  ') + tool_input(name, st.get('input')) + took)
            if st.get('status') == 'error':
                self.errors += 1
                self.out(c(RED, '  ✗ ' + short(text_of(st.get('error')), 1500)))
            else:
                lines = text_of(st.get('output')).rstrip().splitlines()
                for ln in lines[:RESULT_LINES]:
                    self.out(c(DIM, '  │ ' + short(ln, 220)))
                if len(lines) > RESULT_LINES:
                    self.out(c(DIM, f'  │ … {len(lines) - RESULT_LINES} more lines'))
                if not lines:
                    self.out(c(DIM, '  │ (no output)'))
        elif t == 'step_finish':
            tok = part.get('tokens')
            bits = []
            if isinstance(tok, dict):
                for k in ('input', 'output', 'reasoning'):
                    if isinstance(tok.get(k), (int, float)) and tok[k]:
                        bits.append(f'{k} {tok[k]:,}')
                cache = tok.get('cache')
                if isinstance(cache, dict) and cache.get('read'):
                    bits.append(f'cached {cache["read"]:,}')
            why = part.get('reason')
            self.out(c(DIM, '   tokens: ' + (', '.join(bits) or 'n/a') + (f' · {why}' if why else '')))
        elif t == 'error':
            self.errors += 1
            self.out(c(RED, 'ERROR: ' + short(text_of(ev.get('error')), 2000)))
        elif t == 'retry':
            self.out(c(YELLOW, f'! retrying (attempt {ev.get("attempt")}): {short(text_of(ev.get("error")), 500)}'))
        elif t == 'background_wait':
            jobs = ev.get('jobs') or []
            self.out(c(DIM, f'waiting for {len(jobs)} background job(s): '
                            + ', '.join(str(j.get('title') or j.get('kind')) for j in jobs)))
        else:
            self.out(c(DIM, short(json.dumps(ev, ensure_ascii=False), 300)))


def main():
    log = None
    if '--log' in sys.argv:
        log = open(sys.argv[sys.argv.index('--log') + 1], 'a', encoding='utf-8')
    q = queue.Queue()

    def reader():
        for raw in sys.stdin.buffer:
            q.put(raw.decode('utf-8', 'replace'))
        q.put(None)
    threading.Thread(target=reader, daemon=True).start()

    v = View()
    v.out(c(DIM, f'Watching the AI live. Started {time.strftime("%H:%M:%S")}.'))
    while True:
        try:
            line = q.get(timeout=1)
        except queue.Empty:
            v.tick()
            continue
        if line is None:
            break
        if log:
            log.write(line)
            log.flush()
        s = line.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            v.out(s)                                 # plain text from opencode, such as an error
            continue
        try:
            v.event(ev if isinstance(ev, dict) else {'type': '?', 'value': ev})
        except Exception as e:                       # noqa: BLE001 - never stop the view over one odd event
            v.out(c(DIM, f'(could not show an event: {e}) {short(s, 300)}'))
    v.out(c(GREEN if not v.errors else YELLOW,
            f'Session ended after {clock(time.time() - v.start)}: {v.steps} steps, '
            f'{v.tools} tool calls, {v.errors} errors.'))


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
