"""Read and edit Xenia patch files without disturbing their text.

A patch file is a small header (title_name, title_id, hash) followed by
`[[patch]]` blocks. Edits work on whole blocks of text so comments and
formatting survive; the result is always re-checked with tomllib.
"""
import os
import re

try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None

_NAME = re.compile(r'^\s*name\s*=\s*"((?:[^"\\]|\\.)*)"', re.M)
_ENABLED = re.compile(r'^(\s*is_enabled\s*=\s*)(true|false)', re.M)


def safe_title(title):
    """A title usable in a file name on Windows and Linux."""
    t = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', title).strip().rstrip('.')
    return t or 'Game'


def file_name(title_id, title):
    return f'{title_id.upper()} - {safe_title(title)} (Xenia360).patch.toml'


def header_text(title, title_id, hash_, note=''):
    comment = f'  # {note}' if note else ''
    t = title.replace('\\', '\\\\').replace('"', '\\"')
    return f'title_name = "{t}"\ntitle_id = "{title_id.upper()}"\nhash = "{hash_.upper()}"{comment}\n\n'


class PatchFile:
    def __init__(self, path):
        self.path = path
        self.header = ''
        self.blocks = []          # raw text of each [[patch]] block
        if os.path.exists(path):
            self._split(open(path, encoding='utf-8').read())

    def _split(self, text):
        parts = re.split(r'(?m)^(?=\[\[patch\]\]\s*$)', text)
        self.header = parts[0]
        self.blocks = [p.rstrip('\n') + '\n' for p in parts[1:]]

    @property
    def exists(self):
        return os.path.exists(self.path)

    def text(self):
        out = self.header.rstrip('\n') + '\n\n' if self.header.strip() else ''
        return out + '\n'.join(self.blocks)

    def doc(self):
        return tomllib.loads(self.text()) if self.text().strip() else {}

    def names(self):
        return [self.block_name(b) for b in self.blocks]

    @staticmethod
    def block_name(block):
        m = _NAME.search(block)
        return m.group(1) if m else '?'

    @staticmethod
    def block_enabled(block):
        m = _ENABLED.search(block)
        return bool(m and m.group(2) == 'true')

    @staticmethod
    def block_desc(block):
        m = re.search(r'^\s*desc\s*=\s*"((?:[^"\\]|\\.)*)"', block, re.M)
        return m.group(1) if m else ''

    def find(self, name):
        for i, b in enumerate(self.blocks):
            if self.block_name(b) == name:
                return i
        return -1

    def set_enabled(self, name, on):
        i = self.find(name)
        if i >= 0:
            self.blocks[i] = _ENABLED.sub(lambda m: m.group(1) + ('true' if on else 'false'), self.blocks[i], count=1)

    def remove(self, name):
        i = self.find(name)
        if i >= 0:
            del self.blocks[i]

    def upsert(self, block):
        """Add a block, replacing one with the same name."""
        block = block.rstrip('\n') + '\n'
        i = self.find(self.block_name(block))
        if i >= 0:
            self.blocks[i] = block
        else:
            self.blocks.append(block)

    def save(self):
        text = self.text()
        if tomllib is not None:
            tomllib.loads(text)        # refuse to write a broken file
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(text)
        os.replace(tmp, self.path)
