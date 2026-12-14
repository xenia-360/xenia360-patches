#!/usr/bin/env python3
"""Xenia360 Patch Studio: make, test and publish Xenia patches.

Start it with ./studio.sh (Linux) or studio.bat (Windows) from the repository
root; they set everything up. See STUDIO.md for a walkthrough.
"""
import contextlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import x360patch                      # noqa: E402
import patchfile                      # noqa: E402
from patchfile import PatchFile       # noqa: E402

from PySide6 import QtCore, QtGui, QtWidgets   # noqa: E402
from PySide6.QtCore import Qt                  # noqa: E402

APP = 'Xenia360 Patch Studio'
WINDOWS = sys.platform == 'win32'
LINUX = sys.platform.startswith('linux')
MONO = QtGui.QFont('monospace')
MONO.setStyleHint(QtGui.QFont.Monospace)


# ============================================================ paths & data
def data_home():
    if WINDOWS:
        return os.environ.get('APPDATA', os.path.expanduser('~'))
    return os.environ.get('XDG_DATA_HOME', os.path.expanduser('~/.local/share'))


def work_root():
    base = os.environ.get('LOCALAPPDATA', data_home()) if WINDOWS else data_home()
    d = os.path.join(base, 'Xenia360PatchStudio' if WINDOWS else 'xenia360-patch-studio')
    os.makedirs(d, exist_ok=True)
    return d


SETTINGS_PATH = os.path.join(work_root(), 'settings.json')


def load_settings():
    try:
        return json.load(open(SETTINGS_PATH))
    except (OSError, ValueError):
        return {}


def save_settings(s):
    json.dump(s, open(SETTINGS_PATH, 'w'), indent=1)


def xenia360_db():
    return os.path.join(data_home(), 'Xenia360' if WINDOWS else 'xenia360', 'xenia360.db')


def xenia360_app_settings():
    try:
        con = sqlite3.connect(f'file:{xenia360_db()}?mode=ro', uri=True)
        row = con.execute("select value from settings where key='app-settings-v1'").fetchone()
        con.close()
        return json.loads(row[0]) if row else {}
    except (sqlite3.Error, ValueError):
        return {}


def library():
    """[(title, title_id, path)] from the Xenia360 library."""
    try:
        con = sqlite3.connect(f'file:{xenia360_db()}?mode=ro', uri=True)
        cols = [c[1] for c in con.execute('pragma table_info(games)')]
        where = 'where coalesce(archived,0)=0' if 'archived' in cols else ''
        rows = con.execute(f'select title, title_id, path from games {where} order by title collate nocase').fetchall()
        con.close()
        return [(t or os.path.basename(p), (tid or '').upper(), p) for t, tid, p in rows if tid]
    except sqlite3.Error:
        return []


def xenia_storage_roots():
    """Folders where Xenia keeps content/, patches/ and (sometimes) xenia.log."""
    s = xenia360_app_settings()
    roots = []
    content = (s.get('offline_profile') or {}).get('content_root')
    if content:
        roots.append(os.path.dirname(content.rstrip('/\\')))
    if LINUX:
        roots.append(os.path.join(data_home(), 'Xenia'))
    for key in ('xenia_path', 'edge_path'):
        if s.get(key):
            roots.append(os.path.dirname(s[key]))
    seen, out = set(), []
    for r in roots:
        if r and r not in seen and os.path.isdir(r):
            seen.add(r)
            out.append(r)
    return out


def default_patches_dir():
    for r in xenia_storage_roots():
        if os.path.isdir(os.path.join(r, 'patches')):
            return os.path.join(r, 'patches')
    roots = xenia_storage_roots()
    return os.path.join(roots[0], 'patches') if roots else ''


def xenia_logs():
    s = xenia360_app_settings()
    logs = []
    for key in ('xenia_path', 'edge_path'):
        if s.get(key):
            logs.append(os.path.join(os.path.dirname(s[key]), 'xenia.log'))
    for r in xenia_storage_roots():
        logs.append(os.path.join(r, 'xenia.log'))
    # every build Xenia360 installed
    base = os.path.join(data_home(), 'Xenia360' if WINDOWS else 'xenia360', 'xenia')
    for dirpath, _, files in os.walk(base):
        if 'xenia.log' in files:
            logs.append(os.path.join(dirpath, 'xenia.log'))
    return sorted(set(p for p in logs if os.path.isfile(p)), key=os.path.getmtime, reverse=True)


def module_hashes():
    """{title_id: (hash, version note, log path)} from Xenia logs (newest first)."""
    out = {}
    for log in xenia_logs():
        try:
            lines = open(log, encoding='utf-8', errors='replace').read().splitlines()
        except OSError:
            continue
        for i, line in enumerate(lines):
            m = re.search(r'Module Hash:\s*([0-9A-Fa-f]{16})', line)
            if not m:
                continue
            version = ''
            for back in lines[max(0, i - 15):i]:
                v = re.search(r'new version:\s*([\d.]+)', back)
                if v:
                    version = f'title update {v.group(1)}'
            for fwd in lines[i:i + 90]:
                t = re.search(r'Title ID:\s*([0-9A-Fa-f]{8})', fwd)
                if t:
                    out.setdefault(t.group(1).upper(), (m.group(1).upper(), version or 'no title update', log))
                    break
    return out


def title_updates(title_id):
    """Title update packages Xenia has installed for a game."""
    found = []
    for r in xenia_storage_roots():
        content = os.path.join(r, 'content')
        if not os.path.isdir(content):
            continue
        for profile in os.listdir(content):
            d = os.path.join(content, profile, title_id, '000B0000')
            if os.path.isdir(d):
                for f in os.listdir(d):
                    p = os.path.join(d, f)
                    if os.path.isfile(p):
                        found.append(p)
    return sorted(found, key=os.path.getmtime, reverse=True)


def find_dump_tool():
    """x360dump: the unpacker that ships with Patch Studio (studio.sh/.bat get or build it)."""
    exe = 'x360dump.exe' if WINDOWS else 'x360dump'
    s = load_settings()
    cands = [s.get('x360dump'), os.path.join(HERE, 'bin', exe),
             os.path.join(HERE, 'x360dump', 'target', 'release', exe), shutil.which('x360dump')]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


# ============================================================ background work
class _Signals(QtCore.QObject):
    done = QtCore.Signal(object)
    failed = QtCore.Signal(str)


class Task(QtCore.QRunnable):
    def __init__(self, fn, *args):
        super().__init__()
        self.setAutoDelete(False)          # Python keeps it alive until it reports back
        self.fn, self.args, self.sig = fn, args, _Signals()

    def run(self):
        try:
            res = self.fn(*self.args)
        except SystemExit as e:
            self.sig.failed.emit(str(e) or 'failed')
        except Exception as e:                       # noqa: BLE001
            self.sig.failed.emit(f'{type(e).__name__}: {e}')
        else:
            self.sig.done.emit(res)


def captured(fn, *args):
    """Run a print-style toolkit command and return its output."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            fn(*args)
        except SystemExit:
            pass
    return buf.getvalue()


# ============================================================ game context
class Game:
    def __init__(self, title, title_id, path):
        self.title, self.tid, self.path = title, title_id, path
        self.dir = os.path.join(work_root(), title_id)
        os.makedirs(self.dir, exist_ok=True)
        self.image_path = os.path.join(self.dir, 'code.bin')
        self.elf_path = os.path.join(self.dir, f'{title_id}.elf')
        self.meta_path = os.path.join(self.dir, 'studio.json')
        self._img = None

    @property
    def meta(self):
        try:
            return json.load(open(self.meta_path))
        except (OSError, ValueError):
            return {}

    def save_meta(self, **kw):
        m = self.meta
        m.update(kw)
        json.dump(m, open(self.meta_path, 'w'), indent=1)

    def image(self):
        if self._img is None and os.path.exists(self.image_path):
            self._img = x360patch.Image(self.image_path)
        return self._img

    def reset_image(self):
        self._img = None

    def local_file(self):
        d = load_settings().get('patches_dir') or default_patches_dir()
        if not d:
            return None
        return os.path.join(d, patchfile.file_name(self.tid, self.title))

    def repo_file(self):
        d = os.path.join(REPO, 'patches')
        for f in os.listdir(d) if os.path.isdir(d) else []:
            if f.upper().startswith(self.tid) and f.endswith('(Xenia360).patch.toml'):
                return os.path.join(d, f)
        return os.path.join(d, patchfile.file_name(self.tid, self.title))

    def local(self):
        p = self.local_file()
        return PatchFile(p) if p else None

    def hash(self):
        """(hash, version note, source): computed from the prepared code, else from Xenia's logs."""
        m = self.meta
        if m.get('hash') and os.path.exists(self.image_path):
            return (m['hash'], m.get('note', ''), 'computed from the game code')
        h = module_hashes().get(self.tid)
        return (h[0], h[1], 'from Xenia\'s log') if h else None


# ============================================================ small widgets
def btn(text, slot, tip=None):
    b = QtWidgets.QPushButton(text)
    b.clicked.connect(slot)
    if tip:
        b.setToolTip(tip)
    return b


def hint(text):
    l = QtWidgets.QLabel(text)
    l.setWordWrap(True)
    l.setStyleSheet('color:#9db3a7')
    return l


def mono_edit(readonly=True):
    e = QtWidgets.QPlainTextEdit()
    e.setReadOnly(readonly)
    e.setFont(MONO)
    return e


def parse_addr(text):
    t = text.strip().lower().replace('_', '')
    if not t:
        raise ValueError('empty address')
    return int(t, 16)


# ============================================================ Setup tab
class SetupTab(QtWidgets.QWidget):
    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        lay = QtWidgets.QVBoxLayout(self)

        box1 = QtWidgets.QGroupBox('1. Game code')
        l1 = QtWidgets.QVBoxLayout(box1)
        self.code_status = QtWidgets.QLabel()
        self.tu = QtWidgets.QComboBox()
        l1.addWidget(self.code_status)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(QtWidgets.QLabel('Title update:'))
        row.addWidget(self.tu, 1)
        l1.addLayout(row)
        l1.addWidget(btn('Prepare game code', self.prepare, 'Unpack the game\'s code (with its title update) for patching'))
        l1.addWidget(hint('Patches must be made for the exact version Xenia runs. If you play with a title update, keep it selected.'))
        lay.addWidget(box1)

        box2 = QtWidgets.QGroupBox('2. Version hash')
        l2 = QtWidgets.QVBoxLayout(box2)
        self.hash_status = QtWidgets.QLabel()
        self.hash_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        l2.addWidget(self.hash_status)
        l2.addWidget(btn('Refresh', self.refresh))
        l2.addWidget(hint('Xenia only applies a patch file whose hash matches the game version. Patch Studio works it out from the prepared game code (step 1), the same way Xenia does.'))
        lay.addWidget(box2)

        box3 = QtWidgets.QGroupBox('3. Decompiler file (optional, for Ghidra or REA)')
        l3 = QtWidgets.QVBoxLayout(box3)
        self.elf_status = QtWidgets.QLabel()
        r3 = QtWidgets.QHBoxLayout()
        r3.addWidget(btn('Make decompiler file', self.make_elf))
        r3.addWidget(btn('Open work folder', self.open_folder))
        r3.addStretch(1)
        l3.addWidget(self.elf_status)
        l3.addLayout(r3)
        lay.addWidget(box3)

        box4 = QtWidgets.QGroupBox('Working with an AI')
        l4 = QtWidgets.QVBoxLayout(box4)
        l4.addWidget(hint('Copies a short briefing (game, hash, files, rules) that you can paste to your AI so it can continue the work with these tools.'))
        l4.addWidget(btn('Copy AI briefing', self.copy_briefing))
        lay.addWidget(box4)
        lay.addStretch(1)

    def refresh(self):
        g = self.studio.game
        if not g:
            return
        img = os.path.exists(g.image_path)
        m = g.meta
        self.code_status.setText(
            f'✔ Ready ({m.get("note", "prepared")}) — {g.image_path}' if img else '✖ Not prepared yet.')
        self.tu.clear()
        self.tu.addItem('None (base game)', None)
        for p in title_updates(g.tid):
            self.tu.addItem(os.path.basename(p), p)
        if self.tu.count() > 1:
            self.tu.setCurrentIndex(1)
        h = g.hash()
        self.hash_status.setText(f'✔ {h[0]}  ({h[1]}; {h[2]})' if h else '✖ Prepare the game code (step 1) to work it out.')
        self.elf_status.setText(f'✔ {g.elf_path}' if x360patch.elf_is_current(g.elf_path) else
                                'Old file, press Make to rebuild it.' if os.path.exists(g.elf_path) else 'Not made yet.')

    def prepare(self, after=None):
        g = self.studio.game
        tool = find_dump_tool()
        if not tool:
            QtWidgets.QMessageBox.warning(self, APP, 'The unpacker (x360dump) is missing. Start Patch Studio with studio.sh / '
                                          'studio.bat, which sets it up, or set its location in Settings.')
            return
        tu = self.tu.currentData()
        args = [tool, g.path, g.image_path] + (['--title-update', tu] if tu else [])

        def run():
            r = subprocess.run(args, capture_output=True, text=True, timeout=600)
            if r.returncode != 0:
                raise RuntimeError(r.stderr.strip() or r.stdout.strip())
            return r.stdout.strip()

        def done(out):
            g.reset_image()
            try:
                h = x360patch.module_hash(open(g.image_path + '.xex', 'rb').read(), open(g.image_path, 'rb').read())
            except Exception as e:                   # noqa: BLE001
                h = None
                self.studio.log(f'Could not compute the version hash: {e}')
            g.save_meta(note=f'title update {os.path.basename(tu)}' if tu else 'base game', title_update=tu, hash=h)
            self.studio.log(out)
            self.studio.log(captured(x360patch.cmd_info, types.SimpleNamespace(image=g.image_path)))
            self.refresh()
            if after:
                after()
        self.studio.run(f'Preparing {g.title}…', run, done)

    def make_elf(self):
        g = self.studio.game
        img = g.image()
        if not img:
            return self.studio.need_image()
        self.studio.run('Making decompiler file…', lambda: captured(x360patch.build_elf, img, g.elf_path),
                        lambda out: (self.studio.log(out), self.refresh()))

    def open_folder(self):
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(self.studio.game.dir))

    def copy_briefing(self):
        g = self.studio.game
        h = g.hash()
        lf = g.local()
        names = ', '.join(lf.names()) if lf and lf.exists else 'none yet'
        cave = ''
        if g.image() and lf and lf.exists:
            try:
                cave = f'0x{x360patch.next_cave(g.image(), lf.doc()):08X}'
            except Exception:                       # noqa: BLE001
                cave = ''
        py = os.path.join(REPO, '.venv', 'Scripts' if WINDOWS else 'bin', 'python')
        text = f"""Xenia360 patch work: {g.title} ({g.tid})
Module hash: {h[0] + ' (' + h[1] + ')' if h else 'unknown - start the game once in Xenia360'}
Code image: {g.image_path if os.path.exists(g.image_path) else 'not prepared yet (Patch Studio > Setup)'} ({g.meta.get('note', '')})
Decompiler ELF: {g.elf_path if os.path.exists(g.elf_path) else 'not made yet'}
Player's test patch file: {g.local_file()}
Catalog file (publish here, is_enabled = false): {g.repo_file()}
Existing patches: {names}
Next free code-cave address: {cave or 'run: x360patch caves'}
Rules and process: {os.path.join(REPO, 'AGENTS.md')} and {os.path.join(REPO, 'WORKFLOW.md')}
Tools: {py} {os.path.join(HERE, 'x360patch.py')} (info, elf, strings, refs, callers, func, dis, asm, patch, check, caves)
Live memory (Linux): {py} {os.path.join(HERE, 'xmem.py')} (scan, peek; ask the player before watch)
"""
        QtWidgets.QApplication.clipboard().setText(text)
        self.studio.log('AI briefing copied to the clipboard:\n' + text)


# ============================================================ Patches tab
class PatchesTab(QtWidgets.QWidget):
    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        lay = QtWidgets.QVBoxLayout(self)
        lay.addWidget(hint('"Testing" switches a patch on in your own Xenia patches folder. Restart the game to apply changes. '
                           '"Published" means it is in the public catalog (always shipped switched off).'))
        self.table = QtWidgets.QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(['Patch', 'Testing', 'Published', 'Description'])
        self.table.horizontalHeader().setSectionResizeMode(3, QtWidgets.QHeaderView.Stretch)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.itemChanged.connect(self.toggled)
        self.table.doubleClicked.connect(lambda _: self.edit())
        lay.addWidget(self.table, 1)
        row = QtWidgets.QHBoxLayout()
        for text, slot in (('Edit', self.edit), ('Delete', self.delete), ('Check file', self.check),
                           ('Open file', self.open_file), ('Publish selected…', self.publish_selected),
                           ('Publish all…', self.publish_all)):
            row.addWidget(btn(text, slot))
        row.addStretch(1)
        lay.addLayout(row)
        self._loading = False

    def refresh(self):
        g = self.studio.game
        lf = g.local()
        published = set(PatchFile(g.repo_file()).names())
        self._loading = True
        self.table.setRowCount(0)
        for b in (lf.blocks if lf and lf.exists else []):
            r = self.table.rowCount()
            self.table.insertRow(r)
            name = QtWidgets.QTableWidgetItem(PatchFile.block_name(b))
            name.setFlags(name.flags() & ~Qt.ItemIsEditable)
            on = QtWidgets.QTableWidgetItem()
            on.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            on.setCheckState(Qt.Checked if PatchFile.block_enabled(b) else Qt.Unchecked)
            pub = QtWidgets.QTableWidgetItem('yes' if name.text() in published else '—')
            pub.setFlags(pub.flags() & ~Qt.ItemIsEditable)
            desc = QtWidgets.QTableWidgetItem(PatchFile.block_desc(b))
            desc.setFlags(desc.flags() & ~Qt.ItemIsEditable)
            for c, it in enumerate((name, on, pub, desc)):
                self.table.setItem(r, c, it)
        self.table.resizeColumnsToContents()
        self._loading = False

    def selected_names(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        return [self.table.item(r, 0).text() for r in rows]

    def toggled(self, item):
        if self._loading or item.column() != 1:
            return
        lf = self.studio.game.local()
        name = self.table.item(item.row(), 0).text()
        lf.set_enabled(name, item.checkState() == Qt.Checked)
        lf.save()
        self.studio.log(f'{name}: {"on" if item.checkState() == Qt.Checked else "off"} for testing (restart the game to apply).')

    def edit(self):
        names = self.selected_names()
        if names:
            self.studio.make_tab.load_patch(names[0])
            self.studio.tabs.setCurrentWidget(self.studio.make_tab)

    def delete(self):
        names = self.selected_names()
        if not names:
            return
        if QtWidgets.QMessageBox.question(self, APP, f'Delete from your test file:\n{", ".join(names)}?\n'
                                          '(The public catalog is not changed.)') != QtWidgets.QMessageBox.Yes:
            return
        lf = self.studio.game.local()
        for n in names:
            lf.remove(n)
        lf.save()
        self.refresh()

    def check(self):
        g = self.studio.game
        if not g.image():
            return self.studio.need_image()
        self.studio.log(captured(x360patch.cmd_check, types.SimpleNamespace(image=g.image_path, patch=g.local_file())))

    def open_file(self):
        p = self.studio.game.local_file()
        if p and os.path.exists(p):
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(p))

    def publish_selected(self):
        self.publish(self.selected_names())

    def publish_all(self):
        lf = self.studio.game.local()
        self.publish(lf.names() if lf and lf.exists else [])

    def publish(self, names):
        g = self.studio.game
        if not names:
            return
        if not os.path.isdir(os.path.join(REPO, '.git')):
            QtWidgets.QMessageBox.warning(self, APP, 'Publishing needs this Patch Studio to run from a git clone of the patch catalog.')
            return
        msg = (f'Publish to the public catalog (switched off by default):\n\n  ' + '\n  '.join(names) +
               '\n\nOnly publish patches you have tested in the game. This commits and pushes to GitHub.')
        if QtWidgets.QMessageBox.question(self, APP, msg) != QtWidgets.QMessageBox.Yes:
            return
        lf = g.local()
        rf = PatchFile(g.repo_file())
        if not rf.exists:
            rf.header = lf.header
        for n in names:
            block = lf.blocks[lf.find(n)]
            rf.upsert(re.sub(r'(?m)^(\s*is_enabled\s*=\s*)true', r'\1false', block, count=1))
        rf.save()

        def git():
            rel = os.path.relpath(rf.path, REPO)
            out = []
            for cmd in (['git', 'add', rel], ['git', 'commit', '-m', f'{g.title}: {", ".join(names)}'], ['git', 'push']):
                r = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=180)
                out.append(f'$ {" ".join(cmd)}\n{r.stdout}{r.stderr}')
                if r.returncode != 0 and cmd[1] != 'commit':
                    raise RuntimeError('\n'.join(out))
            return '\n'.join(out)
        self.studio.run('Publishing…', git, lambda out: (self.studio.log(out + '\nPublished.'), self.refresh()))


# ============================================================ Make tab
class MakeTab(QtWidgets.QWidget):
    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        lay = QtWidgets.QVBoxLayout(self)
        form = QtWidgets.QFormLayout()
        self.name = QtWidgets.QLineEdit()
        self.desc = QtWidgets.QLineEdit()
        self.author = QtWidgets.QLineEdit(load_settings().get('author', 'Xenia360'))
        form.addRow('Patch name', self.name)
        form.addRow('Description', self.desc)
        form.addRow('Author', self.author)
        lay.addLayout(form)
        lay.addWidget(hint('One row per place you change: the address and the new PowerPC instructions (separate several '
                           'with ";"). Registers can be written r3, f1, cr6; labels work ("ble cr6, skip; … skip: li r3, 0").'))
        self.rows = QtWidgets.QTableWidget(0, 2)
        self.rows.setHorizontalHeaderLabels(['Address', 'New instructions'])
        self.rows.horizontalHeader().setSectionResizeMode(1, QtWidgets.QHeaderView.Stretch)
        self.rows.setFont(MONO)
        self.rows.itemChanged.connect(lambda _: self.timer.start(300))
        lay.addWidget(self.rows, 1)
        r = QtWidgets.QHBoxLayout()
        r.addWidget(btn('Add row', lambda: self.add_row('', '')))
        r.addWidget(btn('Remove row', self.remove_row))
        r.addWidget(btn('Add row at next free cave', self.add_cave, 'Free space after the game code for new code'))
        r.addWidget(btn('Clear', self.clear))
        r.addStretch(1)
        lay.addLayout(r)
        lay.addWidget(QtWidgets.QLabel('Preview (original → new):'))
        self.preview = mono_edit()
        lay.addWidget(self.preview, 1)
        lay.addWidget(QtWidgets.QLabel('Notes (why this works; saved as comments in the file):'))
        self.notes = mono_edit(False)
        self.notes.setMaximumHeight(90)
        lay.addWidget(self.notes)
        lay.addWidget(btn('Save to my patch file (switched on for testing)', self.save))
        self.timer = QtCore.QTimer(self, singleShot=True, timeout=self.update_preview)

    def clear(self):
        self.name.clear()
        self.desc.clear()
        self.notes.clear()
        self.rows.setRowCount(0)
        self.preview.clear()

    def add_row(self, addr, asm):
        r = self.rows.rowCount()
        self.rows.insertRow(r)
        self.rows.setItem(r, 0, QtWidgets.QTableWidgetItem(addr))
        self.rows.setItem(r, 1, QtWidgets.QTableWidgetItem(asm))
        self.timer.start(300)

    def remove_row(self):
        r = self.rows.currentRow()
        if r >= 0:
            self.rows.removeRow(r)
            self.timer.start(300)

    def add_cave(self):
        g = self.studio.game
        img = g.image()
        if not img:
            return self.studio.need_image()
        lf = g.local()
        doc = lf.doc() if lf and lf.exists else {}
        start = x360patch.next_cave(img, doc)
        # also skip caves used by rows in this editor
        for a, words in self.entries(quiet=True):
            if a >= img.text[1]:
                start = max(start, (a + 4 * len(words) + 15) & ~15)
        self.add_row(f'0x{start:08X}', '')

    def entries(self, quiet=False):
        out = []
        for r in range(self.rows.rowCount()):
            a = (self.rows.item(r, 0).text() if self.rows.item(r, 0) else '').strip()
            asm = (self.rows.item(r, 1).text() if self.rows.item(r, 1) else '').strip()
            if not a and not asm:
                continue
            try:
                addr = parse_addr(a)
                words = x360patch.assemble(addr, asm) if asm else []
            except Exception:                       # noqa: BLE001
                if quiet:
                    continue
                raise
            out.append((addr, words))
        return out

    def update_preview(self):
        g = self.studio.game
        img = g.image() if g else None
        if not img:
            self.preview.setPlainText('Prepare the game code first (Setup tab).')
            return
        md = x360patch._cs()
        lines = []
        try:
            for addr, words in self.entries():
                for i, v in enumerate(words):
                    x = addr + 4 * i
                    if not (img.code_start <= x < img.code_end):
                        lines.append(f'0x{x:08X}: OUTSIDE the code range 0x{img.code_start:08X}-0x{img.code_end:08X}')
                        continue
                    old = img.w(x)
                    lines.append(f'0x{x:08X}: {x360patch.dis_word(md, old, x):34} -> {x360patch.dis_word(md, v, x)}')
        except Exception as e:                       # noqa: BLE001
            lines.append(f'Error: {e}')
        self.preview.setPlainText('\n'.join(lines))

    def load_patch(self, name):
        g = self.studio.game
        lf = g.local()
        i = lf.find(name)
        if i < 0:
            return
        block = lf.blocks[i]
        p = next((p for p in lf.doc().get('patch', []) if p.get('name') == name), {})
        self.clear()
        self.name.setText(p.get('name', ''))
        self.desc.setText(p.get('desc', ''))
        self.author.setText(p.get('author', 'Xenia360'))
        self.notes.setPlainText('\n'.join(l.strip()[1:].strip() for l in block.splitlines() if l.strip().startswith('#')))
        md = x360patch._cs()
        entries = sorted((e['address'], e['value']) for e in p.get('be32', []))
        group = []
        for a, v in entries + [(None, None)]:
            if group and (a is None or a != group[-1][0] + 4):
                text = '; '.join(x360patch.dis_word(md, val, ad) for ad, val in group)
                self.add_row(f'0x{group[0][0]:08X}', text)
                group = []
            if a is not None:
                group.append((a, v))
        if any(k for k in p if k not in ('name', 'desc', 'author', 'is_enabled', 'be32')):
            self.studio.log(f'Note: "{name}" also has non-be32 values; edit those in the file directly.')

    def save(self):
        g = self.studio.game
        img = g.image()
        if not img:
            return self.studio.need_image()
        name, desc = self.name.text().strip(), self.desc.text().strip()
        if not name or not desc:
            QtWidgets.QMessageBox.warning(self, APP, 'Give the patch a name and a description.')
            return
        try:
            entries = self.entries()
        except Exception as e:                       # noqa: BLE001
            QtWidgets.QMessageBox.warning(self, APP, f'Assembly error: {e}')
            return
        flat = [(a + 4 * i, v) for a, words in entries for i, v in enumerate(words)]
        if not flat:
            QtWidgets.QMessageBox.warning(self, APP, 'Add at least one change.')
            return
        for x, _ in flat:
            if not (img.code_start <= x < img.code_end):
                QtWidgets.QMessageBox.warning(self, APP, f'0x{x:08X} is outside the game code.')
                return
        if len({x for x, _ in flat}) != len(flat):
            QtWidgets.QMessageBox.warning(self, APP, 'The same address is written twice.')
            return
        h = g.hash()
        lf = g.local()
        if lf is None:
            QtWidgets.QMessageBox.warning(self, APP, 'Set your Xenia patches folder in Settings first.')
            return
        if not lf.exists:
            if not h:
                QtWidgets.QMessageBox.warning(self, APP, 'The version hash is not known yet: prepare the game code (Setup, step 1).')
                return
            lf.header = patchfile.header_text(g.title, g.tid, h[0], h[1])
        clean = lambda s: s.replace('"', "'")
        block = x360patch.toml_block(clean(name), clean(desc), clean(self.author.text().strip() or 'Xenia360'), flat,
                                     [l for l in self.notes.toPlainText().splitlines() if l.strip()], True)
        lf.upsert(block)
        lf.save()
        s = load_settings()
        s['author'] = self.author.text().strip() or 'Xenia360'
        save_settings(s)
        self.studio.log(f'Saved "{name}" to {lf.path} (switched on). Restart the game to test it.')
        self.studio.patches_tab.refresh()


# ============================================================ Explore tab
class ExploreTab(QtWidgets.QWidget):
    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        self.history = []
        lay = QtWidgets.QVBoxLayout(self)
        top = QtWidgets.QHBoxLayout()
        self.query = QtWidgets.QLineEdit(placeholderText='Find text in the game (e.g. Health, Ammo, FOV)')
        self.query.returnPressed.connect(self.find_text)
        top.addWidget(self.query, 1)
        top.addWidget(btn('Find text', self.find_text))
        lay.addLayout(top)
        self.results = QtWidgets.QTableWidget(0, 3)
        self.results.setHorizontalHeaderLabels(['Address', 'Text', 'Code that uses it'])
        self.results.horizontalHeader().setSectionResizeMode(1, QtWidgets.QHeaderView.Stretch)
        self.results.setFont(MONO)
        self.results.doubleClicked.connect(self.result_clicked)
        self.results.setMaximumHeight(220)
        lay.addWidget(self.results)
        nav = QtWidgets.QHBoxLayout()
        self.addr = QtWidgets.QLineEdit(placeholderText='Address, e.g. 0x826D25B0')
        self.addr.returnPressed.connect(lambda: self.goto_text())
        nav.addWidget(self.addr, 1)
        for text, slot in (('Go', self.goto_text), ('Back', self.back), ('Callers', self.callers),
                           ('References', self.references), ('Use in new patch', self.use_in_patch)):
            nav.addWidget(btn(text, slot))
        lay.addLayout(nav)
        self.where = QtWidgets.QLabel()
        lay.addWidget(self.where)
        self.code = QtWidgets.QTableWidget(0, 3)
        self.code.setHorizontalHeaderLabels(['Address', 'Word', 'Instruction (double-click a branch to follow)'])
        self.code.horizontalHeader().setSectionResizeMode(2, QtWidgets.QHeaderView.Stretch)
        self.code.setFont(MONO)
        self.code.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.code.doubleClicked.connect(self.follow)
        lay.addWidget(self.code, 2)
        self.current = None

    def img(self):
        img = self.studio.game.image() if self.studio.game else None
        if not img:
            self.studio.need_image()
        return img

    def find_text(self):
        img = self.img()
        q = self.query.text().strip()
        if not img or not q:
            return
        rx = re.compile(q.encode(), re.I)

        def search():
            hits, seen = [], set()
            for m in re.finditer(rb'[\x20-\x7e]{4,}', img.data):
                s = m.group()
                if rx.search(s) and s not in seen:
                    seen.add(s)
                    a = img.base + m.start()
                    hits.append((a, s.decode()[:100], img.refs(a)[:6]))
                    if len(hits) >= 200:
                        break
            return hits

        def show(hits):
            self.results.setRowCount(0)
            for a, s, refs in hits:
                r = self.results.rowCount()
                self.results.insertRow(r)
                for c, t in enumerate((f'0x{a:08X}', s, ' '.join(f'0x{x:08X}' for x in refs))):
                    self.results.setItem(r, c, QtWidgets.QTableWidgetItem(t))
            self.results.resizeColumnToContents(0)
            self.studio.log(f'{len(hits)} matches for "{q}". Double-click a "code that uses it" address to read the code.')
        self.studio.run('Searching…', search, show)

    def result_clicked(self, idx):
        refs = self.results.item(idx.row(), 2).text().split()
        target = int(refs[0] if refs else self.results.item(idx.row(), 0).text(), 16)
        img = self.studio.game.image()
        if img and not (img.text[0] <= target < img.text[1]):
            self.references(target)        # data: list who uses it instead of disassembling data
            return
        self.goto(target)

    def goto_text(self):
        try:
            self.goto(parse_addr(self.addr.text()))
        except ValueError as e:
            self.studio.log(str(e))

    def goto(self, a, remember=True):
        img = self.img()
        if not img:
            return
        if not img.in_image(a):
            self.studio.log(f'0x{a:08X} is not in the game image.')
            return
        if remember and self.current is not None:
            self.history.append(self.current)
        self.current = a
        self.addr.setText(f'0x{a:08X}')
        f = img.func_of(a)
        start = f[0] if f and a - f[0] < 0x400 else a - 0x40
        end = min(f[1] if f and f[1] - start < 0x800 else a + 0x200, start + 0x800)
        md = x360patch._cs()
        self.code.setRowCount(0)
        sel = 0
        for x in range(start & ~3, end, 4):
            r = self.code.rowCount()
            self.code.insertRow(r)
            v = img.w(x)
            for c, t in enumerate((f'0x{x:08X}', f'{v:08X}', x360patch.dis_word(md, v, x))):
                self.code.setItem(r, c, QtWidgets.QTableWidgetItem(t))
            if x == (a & ~3):
                sel = r
        self.code.selectRow(sel)
        self.code.scrollToItem(self.code.item(sel, 0), QtWidgets.QAbstractItemView.PositionAtCenter)
        if f:
            n = len(img.branches().get(f[0], []))
            self.where.setText(f'Function 0x{f[0]:08X}-0x{f[1]:08X} ({f[1] - f[0]} bytes, {n} direct callers)')
        else:
            self.where.setText('Not inside a listed function (data, a thunk or leaf code).')

    def back(self):
        if self.history:
            self.goto(self.history.pop(), remember=False)

    def follow(self, idx):
        text = self.code.item(idx.row(), 2).text()
        m = re.search(r'0x([0-9a-f]{6,8})\b', text)
        if m and re.match(r'b|bl|bc|beq|bne|blt|bgt|ble|bge|bdnz|bdz', text.split()[0]):
            self.goto(int(m.group(1), 16))

    def selected_addr(self):
        r = self.code.currentRow()
        return int(self.code.item(r, 0).text(), 16) if r >= 0 else self.current

    def callers(self):
        img = self.img()
        if not img or self.current is None:
            return
        f = img.func_of(self.current)
        target = f[0] if f else self.current
        rows = img.branches().get(target, [])
        self.show_list(f'Callers of 0x{target:08X}', [(s, f'{"bl" if call else "b"}') for s, call in rows])

    def references(self, a=None):
        img = self.img()
        if not img:
            return
        if a is None:
            if self.current is None:
                return
            a = self.selected_addr()
        items = [(x, 'code') for x in img.refs(a)]
        # pointers to it stored in data (tables of names, method tables)
        pat = a.to_bytes(4, 'big')
        i = img.data.find(pat)
        while i != -1 and len(items) < 200:
            if i % 4 == 0:
                items.append((img.base + i, 'pointer in data'))
            i = img.data.find(pat, i + 1)
        self.show_list(f'Uses of 0x{a:08X}', items)

    def show_list(self, title, items):
        img = self.studio.game.image()
        self.results.setRowCount(0)
        for a, note in items:
            r = self.results.rowCount()
            self.results.insertRow(r)
            f = img.func_of(a)
            vals = (f'0x{a:08X}', f'{note} in function 0x{f[0]:08X}' if f else note, '' if note == 'pointer in data' else f'0x{a:08X}')
            for c, t in enumerate(vals):
                self.results.setItem(r, c, QtWidgets.QTableWidgetItem(t))
        self.studio.log(f'{title}: {len(items)} found (listed above; double-click to read).')

    def use_in_patch(self):
        a = self.selected_addr()
        if a is None:
            return
        r = self.code.currentRow()
        asm = self.code.item(r, 2).text() if r >= 0 else ''
        self.studio.make_tab.add_row(f'0x{a:08X}', asm)
        self.studio.tabs.setCurrentWidget(self.studio.make_tab)
        self.studio.log('Added the instruction to "Make a patch": change it there.')


# ============================================================ Live tab
class LiveTab(QtWidgets.QWidget):
    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        self.cands = None
        lay = QtWidgets.QVBoxLayout(self)
        if not LINUX:
            lay.addWidget(hint('Live memory search works on Linux only for now. On Windows you can use Cheat Engine '
                               '(see the Xenia Canary game-patches guide).'))
            lay.addStretch(1)
            return
        import xmem
        self.xmem = xmem
        lay.addWidget(hint('Find a number from the game (ammo, credits, health) in memory while you play. '
                           'Enter the value you see, search, change it in the game, search again with the new value. '
                           'This only reads memory and does not slow the game.'))
        self.status = QtWidgets.QLabel()
        lay.addWidget(self.status)
        row = QtWidgets.QHBoxLayout()
        self.value = QtWidgets.QLineEdit(placeholderText='Value shown in the game, e.g. 10800')
        row.addWidget(self.value, 1)
        row.addWidget(btn('First search', self.first))
        row.addWidget(btn('Search again (value changed)', self.again))
        row.addWidget(btn('Refresh values', self.show))
        lay.addLayout(row)
        self.count = QtWidgets.QLabel('')
        lay.addWidget(self.count)
        self.table = QtWidgets.QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(['Type', 'Address', 'Value now'])
        self.table.setFont(MONO)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        lay.addWidget(self.table, 1)
        r2 = QtWidgets.QHBoxLayout()
        r2.addWidget(btn('Find the code that changes it…', self.watch,
                         'Attaches a debugger for a few seconds while you change the value in the game'))
        r2.addWidget(btn('Clear debugger', self.clear_dr, 'Run this if the game ever feels slow after a watch'))
        r2.addStretch(1)
        lay.addLayout(r2)

    def pid(self):
        try:
            p = self.xmem.find_pid(None)
            self.status.setText(f'Game running in Xenia (process {p}).')
            return p
        except SystemExit:
            self.status.setText('Start the game in Xenia first.')
            return None

    def refresh(self):
        if LINUX:
            self.pid()

    def first(self):
        pid = self.pid()
        v = self.value.text().strip().replace(',', '')
        if not pid or not v:
            return
        xm = self.xmem

        def scan():
            enc = xm.encodings(v)
            import array
            cands = {k: array.array('Q') for k in enc}
            with open(f'/proc/{pid}/mem', 'rb', buffering=0) as f:
                for lo, hi in xm.regions(pid):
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
            return cands
        self.studio.run('Searching memory…', scan, self.got)

    def again(self):
        pid = self.pid()
        v = self.value.text().strip().replace(',', '')
        if not pid or not v or not self.cands:
            return
        xm = self.xmem

        def scan():
            enc = xm.encodings(v)
            import array
            out = {}
            with open(f'/proc/{pid}/mem', 'rb', buffering=0) as f:
                for kind, addrs in self.cands.items():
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
            return out
        self.studio.run('Narrowing down…', scan, self.got)

    def got(self, cands):
        self.cands = cands
        total = sum(len(v) for v in cands.values())
        self.count.setText(f'{total} places found. ' + ('Change the value in the game, then "Search again".' if total > 20
                                                        else 'Few enough: select one and find the code that changes it.'))
        self.show()

    def show(self):
        pid = self.pid()
        if not pid or not self.cands:
            return
        fmt = {'u32': ('>I', 4), 'f32': ('>f', 4), 'u16': ('>H', 2)}
        self.table.setRowCount(0)
        import struct
        with open(f'/proc/{pid}/mem', 'rb', buffering=0) as f:
            for kind, addrs in self.cands.items():
                for a in list(addrs)[:200]:
                    try:
                        f.seek(a)
                        val = struct.unpack(fmt[kind][0], f.read(fmt[kind][1]))[0]
                    except OSError:
                        continue
                    r = self.table.rowCount()
                    self.table.insertRow(r)
                    for c, t in enumerate((kind, f'0x{self.xmem.guest_of(a):08X}', str(val))):
                        self.table.setItem(r, c, QtWidgets.QTableWidgetItem(t))

    def watch(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()})[:4]
        if not rows:
            QtWidgets.QMessageBox.information(self, APP, 'Select up to 4 addresses in the list first.')
            return
        addrs = [self.table.item(r, 1).text() for r in rows]
        secs, ok = QtWidgets.QInputDialog.getInt(
            self, APP, 'This attaches a debugger to Xenia for a few seconds and stops at the first change.\n'
            'The game may stutter while it is attached. Press OK, then change the value in the game\n'
            '(buy, shoot, use an item) within the time below.\n\nSeconds:', 10, 3, 15)
        if not ok:
            return
        out = os.path.join(work_root(), 'watch.json')
        py = sys.executable
        cmd = [py, os.path.join(HERE, 'xmem.py'), 'watch', ','.join(a[2:] for a in addrs), '--seconds', str(secs), '--out', out]

        def run():
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=secs + 30)
            return r.stdout + r.stderr, json.load(open(out))

        def done(res):
            text, d = res
            self.studio.log(text)
            if not d.get('hit'):
                self.studio.log('No change seen. Try again and change the value sooner.')
                return
            regs = d.get('regs', {})
            hints = []
            for k in ('rcx', 'r8', 'rdx'):
                try:
                    v = int(regs.get(k, '0'), 16)
                except ValueError:
                    continue
                if 0x82000000 <= v < 0x83000000 and v not in hints:
                    hints.append(v)
            if hints:
                self.studio.log('The change came from game code near ' + ', '.join(f'0x{h:08X}' for h in hints) +
                                '. That is usually the return address right after the call that made the change; '
                                'opened it in Explore.')
                self.studio.explore_tab.goto(hints[0])
                self.studio.tabs.setCurrentWidget(self.studio.explore_tab)
            else:
                self.studio.log('Caught the change but could not tell which game code did it. Details: ' + out)
        self.studio.log(f'Watching {", ".join(addrs)} for {secs} s: change the value in the game now.')
        self.studio.run('Watching…', run, done)

    def clear_dr(self):
        out = subprocess.run([sys.executable, os.path.join(HERE, 'xmem.py'), 'clear'], capture_output=True, text=True)
        self.studio.log(out.stdout + out.stderr)


# ============================================================ AI agent tab
AI_TASKS = [
    ('Infinite Ammo', 'RECIPES.md section 1'),
    ('Invincibility (infinite health)', 'RECIPES.md section 2'),
    ('Infinite Money / Credits', 'RECIPES.md section 1'),
    ('Unlimited Items (med packs etc.)', 'RECIPES.md section 1'),
    ('One-Hit Kills', 'RECIPES.md section 3'),
    ('60 FPS', 'RECIPES.md section 4'),
    ('Unlock FPS', 'RECIPES.md section 4'),
    ('Skip Intro Logos', 'RECIPES.md section 5'),
    ('Disable Motion Blur', 'RECIPES.md section 6'),
    ('Disable Depth of Field', 'RECIPES.md section 6'),
    ('Disable Bloom', 'RECIPES.md section 6'),
    ('Disable Vignette', 'RECIPES.md section 6'),
    ('Wider Field of View', 'RECIPES.md section 7'),
]

# REA tools for static analysis only (no debuggers, devices or captures).
REA_TOOLS = ['open_binary', 'binary_session', 'binary_overview', 'close_binary', 'procedure_pseudo_code',
             'procedure_assembly', 'procedure_callers', 'procedure_callees', 'procedure_references', 'procedure_info',
             'procedure_address', 'analyze_function', 'batch_decompile', 'xrefs', 'find_xrefs_to_name', 'search_strings',
             'list_strings', 'search_bytes', 'read_bytes', 'read_function_instructions', 'inspect_native_instruction',
             'inspect_address_context', 'resolve_containing_procedure', 'list_procedures', 'search_procedures',
             'inspect_analysis_view', 'get_call_graph', 'build_call_path', 'trace_call_path', 'address_name',
             'list_segments', 'inspect_analysis_settings', 'update_analysis_settings']


def opencode_config():
    p = os.path.expanduser('~/.config/opencode/opencode.json')
    try:
        return json.loads(open(p, encoding='utf-8').read(), strict=False)
    except (OSError, ValueError):
        return {}


def opencode_models():
    """Models from the user's opencode config, the default first."""
    c = opencode_config()
    out = []
    allm = [f'{pn}/{mid}' for pn, prov in (c.get('provider') or {}).items() for mid in (prov.get('models') or {})]
    qwen4 = [m for m in allm if 'qwen4' in m.lower() and not re.search(r'-(524k|1m)$', m)]
    for m in [load_settings().get('ai_model')] + qwen4[:1] + [c.get('model'), c.get('small_model')]:
        if m and m not in out:
            out.append(m)
    for pname, prov in (c.get('provider') or {}).items():
        for mid in (prov.get('models') or {}):
            full = f'{pname}/{mid}'
            if full not in out:
                out.append(full)
    return out


DEFAULT_THINKING = 'model default'


def model_variants(model):
    """Thinking levels (opencode variants) the user's config gives this model."""
    pn, _, mid = model.partition('/')
    prov = (opencode_config().get('provider') or {}).get(pn) or {}
    return list(((prov.get('models') or {}).get(mid) or {}).get('variants') or {})


def find_opencode():
    s = load_settings().get('opencode')
    for c in (s, shutil.which('opencode'), '/home/linuxbrew/.linuxbrew/bin/opencode',
              os.path.expanduser('~/.opencode/bin/opencode'), os.path.expanduser('~/.local/bin/opencode')):
        if c and os.path.isfile(c):
            return c
    return None


def launch_in_terminal(argv, cwd):
    if WINDOWS:
        subprocess.Popen(['cmd', '/c', 'start', 'Xenia360 AI', 'cmd', '/k'] + argv, cwd=cwd)
        return 'a new command window'
    for term, pre in (('konsole', ['--workdir', cwd, '-e']), ('gnome-terminal', [f'--working-directory={cwd}', '--']),
                      ('kgx', ['--working-directory', cwd, '--']), ('xfce4-terminal', ['--working-directory', cwd, '-x']),
                      ('alacritty', ['--working-directory', cwd, '-e']), ('kitty', ['--directory', cwd]),
                      ('wezterm', ['start', '--cwd', cwd, '--']), ('xterm', ['-e'])):
        t = shutil.which(term)
        if t:
            subprocess.Popen([t] + pre + argv, cwd=cwd, start_new_session=True)
            return term
    raise RuntimeError('no terminal program found (install Konsole, GNOME Terminal or xterm)')


class AiTab(QtWidgets.QWidget):
    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        lay = QtWidgets.QVBoxLayout(self)
        lay.addWidget(hint('Your AI (opencode with REA) finds the patches from the game code: the game does not need to run. '
                           'Tick what you want, press Start, and follow along in the window that opens. '
                           'New patches appear in the Patches tab, switched on for testing.'))
        box = QtWidgets.QGroupBox('What to make')
        grid = QtWidgets.QGridLayout(box)
        self.checks = []
        for i, (name, _) in enumerate(AI_TASKS):
            c = QtWidgets.QCheckBox(name)
            self.checks.append(c)
            grid.addWidget(c, i // 3, i % 3)
        lay.addWidget(box)
        self.suggest = QtWidgets.QCheckBox('Also suggest other good patches for this game (listed only, not made)')
        self.suggest.setChecked(True)
        lay.addWidget(self.suggest)
        lay.addWidget(QtWidgets.QLabel('Anything else (optional):'))
        self.custom = QtWidgets.QPlainTextEdit()
        self.custom.setPlaceholderText('e.g. "Make the stasis recharge instantly" or "The 60 FPS patch makes the game too fast: fix it"')
        self.custom.setMaximumHeight(80)
        lay.addWidget(self.custom)
        form = QtWidgets.QFormLayout()
        self.model = QtWidgets.QComboBox()
        self.model.setEditable(True)
        form.addRow('AI model', self.model)
        self.thinking = QtWidgets.QComboBox()
        self.thinking.setToolTip('How hard the model thinks before each step (its opencode variants). '
                                 '"high" is a good balance; "xhigh" is slower and fills the context faster.')
        form.addRow('Thinking', self.thinking)
        self.model.currentTextChanged.connect(self.fill_thinking)
        lay.addLayout(form)
        lay.addWidget(hint('Context: 32k is enough for intro skips and "spend" patches; use 64k or more for ammo, health and '
                           'FPS, 128k+ for graphics, FOV and code caves. Bigger models find patches more reliably.'))
        row = QtWidgets.QHBoxLayout()
        row.addWidget(btn('Start AI agent', self.start))
        row.addWidget(btn('Copy task for another AI', self.copy_task))
        row.addStretch(1)
        lay.addLayout(row)
        lay.addWidget(QtWidgets.QLabel('Live progress (updates every 20 seconds while the AI works on this game):'))
        self.progress = mono_edit()
        lay.addWidget(self.progress, 1)
        self.poll = QtCore.QTimer(self, interval=20000, timeout=self.update_progress)
        self.poll.start()
        self._polling = False

    def refresh(self):
        if self.model.count() == 0:
            for m in opencode_models():
                self.model.addItem(m)
            self.fill_thinking()
        self.update_progress()

    def fill_thinking(self, *_):
        levels = model_variants(self.model.currentText().strip())
        self.thinking.clear()
        self.thinking.addItems(levels + [DEFAULT_THINKING])
        want = load_settings().get('ai_thinking', 'high')
        pick = next((x for x in (want, 'high', 'medium') if x in levels or x == DEFAULT_THINKING), DEFAULT_THINKING)
        self.thinking.setCurrentText(pick)

    def model_arg(self):
        """The -m value: provider/model, plus #level when a thinking level is chosen."""
        model = self.model.currentText().strip()
        level = self.thinking.currentText().strip()
        return f'{model}#{level}' if level and level != DEFAULT_THINKING else model

    def update_progress(self):
        g = self.studio.game
        oc = find_opencode()
        if not g or not oc or self._polling or self.studio.tabs.currentWidget() is not self:
            return
        self._polling = True
        prefix = f'{g.title.replace(chr(34), chr(39))}:'

        def read():
            r = subprocess.run([oc, 'session', 'list'], cwd=REPO, capture_output=True, text=True, timeout=30)
            rows = [l.split('\t') for l in r.stdout.splitlines() if '\t' in l]
            mine = [row for row in rows if len(row) >= 2 and row[1].startswith(prefix)]
            if not mine:
                return None
            sid, title = mine[0][0], mine[0][1]
            e = subprocess.run([oc, 'session', 'export', sid], cwd=REPO, capture_output=True, text=True, timeout=60)
            d = json.loads(e.stdout)
            lines = []
            for m in d.get('messages', [])[-25:]:
                t = time.strftime('%H:%M', time.localtime(m.get('time', {}).get('created', 0) / 1000))
                for c in m.get('content', []):
                    if c.get('type') == 'text' and m.get('type') == 'assistant' and c.get('text', '').strip():
                        lines.append(f'{t}  AI: ' + c['text'].strip().replace('\n', ' ')[:300])
                    elif c.get('type') == 'tool':
                        inp = c.get('state', {}).get('input') or {}
                        what = inp.get('command') or inp.get('procedure') or inp.get('pattern') or inp.get('path') or inp.get('address') or ''
                        lines.append(f'{t}  {c.get("name", "tool")}: {str(what)[:140]}')
            running = subprocess.run(['pgrep', '-f', 'ai-run.sh'], capture_output=True).returncode == 0 if not WINDOWS else True
            return title, lines[-18:], running

        def show(res):
            self._polling = False
            if not res:
                self.progress.setPlainText('No AI session for this game yet.')
                return
            title, lines, running = res
            head = f'Working on: {title}' if running else f'Last session: {title} (the AI run has ended)'
            self.progress.setPlainText(head + '\n\n' + '\n'.join(lines))
            self.progress.verticalScrollBar().setValue(self.progress.verticalScrollBar().maximum())

        task = Task(read)
        task.sig.done.connect(show)
        task.sig.failed.connect(lambda e: setattr(self, '_polling', False))
        self.studio._tasks.add(task)
        task.sig.done.connect(lambda _: self.studio._tasks.discard(task))
        task.sig.failed.connect(lambda _: self.studio._tasks.discard(task))
        self.studio.pool.start(task)

    def chosen(self):
        names = [c.text() for c in self.checks if c.isChecked()]
        extra = self.custom.toPlainText().strip()
        return names, extra

    def ensure_ready(self, then):
        """Prepare game code and the decompiler file if missing, then call `then`."""
        g = self.studio.game
        if not os.path.exists(g.image_path) or not g.meta.get('hash'):
            self.studio.log('Preparing the game code first…')
            self.studio.setup_tab.refresh()
            self.studio.setup_tab.prepare(after=lambda: self.ensure_ready(then))
            return
        if not x360patch.elf_is_current(g.elf_path):
            self.studio.run('Making the decompiler file…', lambda: captured(x360patch.build_elf, g.image(), g.elf_path),
                            lambda out: (self.studio.log(out), then()))
            return
        then()

    def task_text(self, names=None, extra=None, suggest=None):
        g = self.studio.game
        if names is None:
            names, extra = self.chosen()
        if suggest is None:
            suggest = self.suggest.isChecked()
        recipes = {n: r for n, r in AI_TASKS}
        py = os.path.join(REPO, '.venv', 'Scripts' if WINDOWS else 'bin', 'python')
        tool = f'"{py}" "{os.path.join(HERE, "x360patch.py")}"'
        local = g.local_file()
        h = g.hash()
        wants = '\n'.join(f'- **{n}** (method: {recipes[n]})' for n in names)
        if extra:
            wants += f'\n- Also: {extra}'
        wants += '''

Each item is a goal, not a literal name. Apply it to this game's own version
of the idea:
- money: gold, souls, orbs, credits, scrap, parts…
- ammo: bullets, arrows, magic, throwables, energy…
- health: health, lives, shields, armour…
- items: healing items and other consumables…
Name the patch after what the game calls it (for example "Infinite Red Orbs").
If the game has nothing like an item (no ammo in a fighting game), skip it and
say why. Do not make unrelated patches instead.'''
        if suggest:
            wants += '''

Then list up to 5 other patches that would suit this game (with where you saw
the evidence: strings, functions). Do not make those; the player will choose.'''
        notes_path = os.path.join(g.dir, 'notes.md')
        notes = ''
        if os.path.exists(notes_path):
            notes = ('\n## Notes from earlier sessions (leads, not confirmed)\n' +
                     open(notes_path, encoding='utf-8').read().strip() + '\n'
                     f'\nAdd anything useful you learn to `{notes_path}` for the next session.\n')
        return f"""# Task: make Xenia patches for {g.title} ({g.tid})

You are making patches for the Xenia360 patch catalog. Work only from the game's
code (static analysis); the player is not running the game.

## Make these
{wants}

## The game
- Title: {g.title}, Title ID: {g.tid}
- Version: {g.meta.get('note', '')}, module hash **{h[0] if h else '?'}**
- Code image (use with the tools): `{g.image_path}`
- Decompiler file (open with REA): `{g.elf_path}`
- Player's test patch file (save patches here): `{local}`

{notes}
## How
1. Read `RECIPES.md` (how to find each kind of patch) and `AGENTS.md` (rules) in
   `{REPO}`. `WORKFLOW.md` has more detail and a complete worked example.
2. Open the game in REA: `open_binary` with path `{g.elf_path}` and provider_id
   `ghidra`. The first analysis takes a few minutes; wait for it.
3. Search strings, follow references, decompile functions, and confirm what
   the code does before changing it. Use `{tool} dis {g.image_path} START END`
   for exact instructions (REA cannot decompile VMX128 code).
4. Save each patch with:
   `{tool} patch {g.image_path} --name "NAME" --desc "WHAT IT DOES" --at 0xADDRESS "INSTRUCTIONS" --comment "WHY" --save "{local}" --title "{g.title}" --title-id {g.tid} --hash {h[0] if h else 'HASH'}`
   (several `--at` for several places; registers as r3/f1/cr6; labels work).
   Code caves: `{tool} caves {g.image_path} "{local}"` gives the next free
   address.
5. Check the file: `{tool} check {g.image_path} "{local}"`.
6. Do not commit or publish anything. The player tests first.

## Working tips (your context is limited)
- Work on the goal(s) above only, and save a patch as soon as you are confident
  in it; then report.
- Keep tool output small: ask REA for `detail: "summary"` first, disassemble
  short ranges, filter string searches with a precise regex.
- REA answers are large JSON. Decompile one function at a time and read big
  ones in pages; never ask `rea_batch_decompile` for `detail: "complete"`.
  For a quick look at a few instructions, `{tool} dis {g.image_path} 0xSTART 0xEND`
  is much smaller than REA.
- To turn instructions into hex use `{tool} asm 0xADDRESS "li r3, 0; blr"`
  (it handles branches and labels). Do not call capstone or keystone yourself.
- Write what you learn (addresses and what they do) into `{notes_path}` as you go,
  so the next session starts from it.
- Put any helper files you write in `{os.path.join(g.dir, 'scratch')}`.
- If a goal turns out to be impossible from the code alone, stop and say so
  instead of searching forever.

## When you finish
For every patch, report:
- the patch name;
- what it does;
- exactly how to test it in the game;
- anything to watch for.

For anything you could not find, say what you tried and what you would need
(for example a short live-memory session).
"""

    def write_agent_config(self):
        g = self.studio.game
        model = self.model.currentText().strip()
        s = load_settings()
        s['ai_model'] = model
        s['ai_thinking'] = self.thinking.currentText().strip() or DEFAULT_THINKING
        save_settings(s)
        perm = {'rea_*': 'deny'}
        perm.update({f'rea_{t}': 'allow' for t in REA_TOOLS})
        perm['external_directory'] = {'*': 'deny', f'{REPO}/**': 'allow', f'{work_root()}/**': 'allow',
                                      f'{os.path.dirname(g.local_file())}/**': 'allow'}
        perm['bash'] = {'*': 'allow', 'git push*': 'deny', 'git commit*': 'deny', '*xmem.py watch*': 'deny'}
        cfg = {'$schema': 'https://opencode.ai/config.json', 'default_agent': 'xenia360-patcher',
               'agent': {'xenia360-patcher': {
                   'description': 'Makes Xenia game patches for the Xenia360 catalog with REA and the Patch Studio tools',
                   'mode': 'primary', 'model': model, 'permission': perm}}}
        d = os.path.join(REPO, '.opencode')
        os.makedirs(d, exist_ok=True)
        json.dump(cfg, open(os.path.join(d, 'opencode.json'), 'w'), indent=1)

    def start(self):
        names, extra = self.chosen()
        if not names and not extra:
            QtWidgets.QMessageBox.information(self, APP, 'Tick at least one patch, or describe what you want.')
            return
        oc = find_opencode()
        if not oc:
            QtWidgets.QMessageBox.warning(self, APP, 'opencode was not found. Install it, or use "Copy task for another AI".')
            return

        def go():
            g = self.studio.game
            os.makedirs(os.path.join(g.dir, 'scratch'), exist_ok=True)
            self.write_agent_config()
            model = self.model_arg()
            goals = [([n], None) for n in names] + ([([], extra)] if extra else [])
            steps = []
            for i, (gn, ge) in enumerate(goals, 1):
                label = gn[0] if gn else 'Your request'
                path = os.path.join(g.dir, f'ai-task-{i}.md')
                last = i == len(goals)
                open(path, 'w', encoding='utf-8').write(self.task_text(gn, ge, suggest=last and self.suggest.isChecked()))
                steps.append((label, path))
            script = self.write_runner(oc, model, steps)
            try:
                where = launch_in_terminal(script, REPO)
            except Exception as e:                   # noqa: BLE001
                self.studio.log(f'Could not open a terminal: {e}. Run: {" ".join(script)}')
                return
            self.studio.log(f'Started your AI in {where} with {model}: {len(steps)} goal(s), one fresh session each '
                            f'({", ".join(l for l, _ in steps)}). New patches show up in the Patches tab.')
        self.ensure_ready(go)

    def write_runner(self, oc, model, steps):
        """A script that runs one opencode session per goal, in order."""
        g = self.studio.game
        title = g.title.replace('"', "'")
        # --format json streams every step; ocview.py shows it readably (thinking, tool calls, results)
        # with a ticking "working" line, and saves the raw events to ai-log-N.jsonl.
        view = os.path.join(HERE, 'ocview.py')
        py = sys.executable
        if WINDOWS and os.path.basename(py).lower() == 'pythonw.exe':
            py = os.path.join(os.path.dirname(py), 'python.exe')
        if WINDOWS:
            path = os.path.join(g.dir, 'ai-run.bat')
            lines = ['@echo off', f'cd /d "{REPO}"']
            for i, (label, task) in enumerate(steps, 1):
                lines += [f'echo.', f'echo ===== Goal {i}/{len(steps)}: {label} =====',
                          f'"{oc}" run --format json --thinking --agent xenia360-patcher -m "{model}" '
                          f'--title "{title}: {label}" "Read the file {task} and do the task it describes." '
                          f'| "{py}" -u "{view}" --log "{os.path.join(g.dir, f"ai-log-{i}.jsonl")}"']
            lines += ['echo.', 'echo All goals done. New patches are in the Patch Studio Patches tab.', 'pause']
            open(path, 'w').write('\r\n'.join(lines) + '\r\n')
            return [path]
        path = os.path.join(g.dir, 'ai-run.sh')
        lines = ['#!/usr/bin/env bash', f'cd "{REPO}"']
        for i, (label, task) in enumerate(steps, 1):
            lines += [f'printf "\\n===== Goal {i}/{len(steps)}: {label} =====\\n\\n"',
                      f'"{oc}" run --format json --thinking --agent xenia360-patcher -m "{model}" '
                      f'--title "{title}: {label}" "Read the file {task} and do the task it describes." '
                      f'| "{py}" -u "{view}" --log "{os.path.join(g.dir, f"ai-log-{i}.jsonl")}"']
        lines += ['printf "\\nAll goals done. New patches are in the Patch Studio Patches tab.\\n"',
                  'read -r -p "Press Enter to close. " _']
        open(path, 'w').write('\n'.join(lines) + '\n')
        os.chmod(path, 0o755)
        return ['bash', path]

    def copy_task(self):
        g = self.studio.game
        if not g:
            return

        def go():
            QtWidgets.QApplication.clipboard().setText(self.task_text())
            self.studio.log('Task copied to the clipboard. Paste it to your AI (it needs REA or Ghidra and a shell).')
        self.ensure_ready(go)


# ============================================================ main window
class Studio(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP)
        self.resize(1280, 860)
        self.game = None
        self._tasks = set()
        self.pool = QtCore.QThreadPool.globalInstance()
        split = QtWidgets.QSplitter()
        left = QtWidgets.QWidget()
        ll = QtWidgets.QVBoxLayout(left)
        ll.addWidget(QtWidgets.QLabel('<b>Your games</b>'))
        self.filter = QtWidgets.QLineEdit(placeholderText='Search')
        self.filter.textChanged.connect(self.fill_games)
        ll.addWidget(self.filter)
        self.games = QtWidgets.QListWidget()
        self.games.currentItemChanged.connect(self.pick)
        ll.addWidget(self.games, 1)
        ll.addWidget(btn('Settings', self.settings))
        split.addWidget(left)

        right = QtWidgets.QWidget()
        rl = QtWidgets.QVBoxLayout(right)
        self.header = QtWidgets.QLabel('Pick a game on the left.')
        self.header.setStyleSheet('font-size:18px; font-weight:600')
        rl.addWidget(self.header)
        self.tabs = QtWidgets.QTabWidget()
        self.setup_tab = SetupTab(self)
        self.patches_tab = PatchesTab(self)
        self.make_tab = MakeTab(self)
        self.explore_tab = ExploreTab(self)
        self.live_tab = LiveTab(self)
        self.ai_tab = AiTab(self)
        for t, name in ((self.ai_tab, 'AI agent'), (self.patches_tab, 'Patches'), (self.make_tab, 'Make a patch'),
                        (self.explore_tab, 'Explore code'), (self.live_tab, 'Live memory'), (self.setup_tab, 'Setup')):
            self.tabs.addTab(t, name)
        self.tabs.setEnabled(False)
        self.tabs.currentChanged.connect(lambda _: self.refresh_tab())
        vs = QtWidgets.QSplitter(Qt.Vertical)
        vs.addWidget(self.tabs)
        self.out = mono_edit()
        vs.addWidget(self.out)
        vs.setSizes([620, 200])
        rl.addWidget(vs, 1)
        split.addWidget(right)
        split.setSizes([300, 980])
        self.setCentralWidget(split)
        self.busy = QtWidgets.QLabel()
        self.statusBar().addPermanentWidget(self.busy)
        self.all_games = library()
        self.fill_games()
        if not self.all_games:
            self.log(f'No games found in the Xenia360 library ({xenia360_db()}). Add games in Xenia360 first.')
        self.log(f'Work folder: {work_root()}\nXenia patches folder: {load_settings().get("patches_dir") or default_patches_dir()}')

    def fill_games(self):
        q = self.filter.text().lower()
        self.games.clear()
        for title, tid, path in self.all_games:
            if q in title.lower() or q in tid.lower():
                it = QtWidgets.QListWidgetItem(f'{title}\n{tid}')
                it.setData(Qt.UserRole, (title, tid, path))
                self.games.addItem(it)

    def pick(self, item, _prev=None):
        if not item:
            return
        title, tid, path = item.data(Qt.UserRole)
        self.game = Game(title, tid, path)
        self.header.setText(f'{title}  ·  {tid}')
        self.tabs.setEnabled(True)
        self.make_tab.clear()
        self.refresh_tab()

    def refresh_tab(self):
        if not self.game:
            return
        t = self.tabs.currentWidget()
        if hasattr(t, 'refresh'):
            t.refresh()

    def log(self, text):
        self.out.appendPlainText(text.rstrip())

    def need_image(self):
        self.log('Prepare the game code first (Setup tab, step 1).')
        self.tabs.setCurrentWidget(self.setup_tab)

    def run(self, label, fn, done):
        self.busy.setText(label)
        QtWidgets.QApplication.setOverrideCursor(Qt.BusyCursor)
        task = Task(fn)
        self._tasks.add(task)

        def finish():
            self._tasks.discard(task)
            self.busy.setText('')
            QtWidgets.QApplication.restoreOverrideCursor()
        task.sig.done.connect(lambda r: (finish(), done(r)))
        task.sig.failed.connect(lambda e: (finish(), self.log('Error: ' + e)))
        self.pool.start(task)

    def settings(self):
        s = load_settings()
        d = QtWidgets.QDialog(self)
        d.setWindowTitle('Settings')
        f = QtWidgets.QFormLayout(d)
        patches = QtWidgets.QLineEdit(s.get('patches_dir') or default_patches_dir())
        binary = QtWidgets.QLineEdit(s.get('x360dump') or find_dump_tool() or '')
        f.addRow('Xenia patches folder', patches)
        f.addRow('Unpacker (x360dump)', binary)
        f.addRow(hint('The patches folder is where Xenia reads patch files (your test copies go here).'))
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        bb.accepted.connect(d.accept)
        bb.rejected.connect(d.reject)
        f.addRow(bb)
        if d.exec():
            s['patches_dir'] = patches.text().strip()
            s['x360dump'] = binary.text().strip()
            save_settings(s)
            self.refresh_tab()


def theme(app):
    app.setStyle('Fusion')
    p = QtGui.QPalette()
    bg, base, text, accent = QtGui.QColor('#0b140f'), QtGui.QColor('#111d16'), QtGui.QColor('#e8f0ec'), QtGui.QColor('#7ac143')
    for role, c in ((QtGui.QPalette.Window, bg), (QtGui.QPalette.Base, base), (QtGui.QPalette.AlternateBase, bg),
                    (QtGui.QPalette.Text, text), (QtGui.QPalette.WindowText, text), (QtGui.QPalette.Button, QtGui.QColor('#18261d')),
                    (QtGui.QPalette.ButtonText, text), (QtGui.QPalette.Highlight, accent),
                    (QtGui.QPalette.HighlightedText, QtGui.QColor('#06120a')), (QtGui.QPalette.ToolTipBase, base),
                    (QtGui.QPalette.ToolTipText, text), (QtGui.QPalette.PlaceholderText, QtGui.QColor('#6f857a'))):
        p.setColor(role, c)
    app.setPalette(p)
    app.setStyleSheet('QGroupBox{border:1px solid #23402c;border-radius:8px;margin-top:14px;padding:10px}'
                      'QGroupBox::title{subcontrol-origin:margin;left:10px;color:#b6ec6c}'
                      'QPushButton{padding:6px 12px;border:1px solid #2f5a3a;border-radius:6px}'
                      'QPushButton:hover{border-color:#7ac143}')


def main():
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName(APP)
    icon = os.path.join(REPO, 'tools', 'studio-icon.svg')
    if os.path.exists(icon):
        app.setWindowIcon(QtGui.QIcon(icon))
    theme(app)
    w = Studio()
    w.show()
    sys.exit(app.exec())


if __name__ == '__main__':
    main()
