// Copied from Xenia360 (src/library/gamefile.rs): find and read default.xex in a game file.
//! Reading inside game containers: the `default.xex` of every format Xenia
//! Canary launches, and the title name and icon a package header carries.
//!
//! Formats, ported from Xenia Canary (src/xenia/vfs/devices/,
//! src/xenia/kernel/xam/xcontent/xcontent.h) and Exzap's ZArchive:
//!
//! * XEX2 executable: the file itself.
//! * GDFX disc image (`.iso`, `.xiso`): see `scanner::iso_default_xex`.
//! * STFS package (XBLA, `CON `/`LIVE`/`PIRS` with volume type 0): 4 KiB
//!   blocks after the header (rounded up to 4 KiB), interleaved with hash
//!   tables; files follow block chains kept in the level-0 hash entries.
//! * SVOD package (Games on Demand, volume type 1): the header file plus
//!   `<header>.data/Data0000…`, a GDFX file system in 2 KiB blocks broken
//!   up by hash tables.
//! * ZArchive (`.zar`): zstd-compressed 64 KiB blocks, a 144-byte footer
//!   (big-endian, magic 0x169F52D6 last) and a file tree.

use std::fs;
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};

/// Executables beyond this are not real games.
const MAX_XEX: usize = 256 << 20;

fn read_at(f: &mut fs::File, offset: u64, len: usize) -> Result<Vec<u8>, String> {
    f.seek(SeekFrom::Start(offset)).map_err(|e| e.to_string())?;
    let mut buf = vec![0u8; len];
    f.read_exact(&mut buf).map_err(|_| "the file ends early".to_string())?;
    Ok(buf)
}

fn be16(b: &[u8], at: usize) -> u16 {
    u16::from_be_bytes([b[at], b[at + 1]])
}
fn be32(b: &[u8], at: usize) -> u32 {
    u32::from_be_bytes(b[at..at + 4].try_into().unwrap())
}
fn le24(b: &[u8], at: usize) -> u32 {
    u32::from(b[at]) | u32::from(b[at + 1]) << 8 | u32::from(b[at + 2]) << 16
}
fn le32(b: &[u8], at: usize) -> u32 {
    u32::from_le_bytes(b[at..at + 4].try_into().unwrap())
}

/// The game's `default.xex`, whatever container it is in.
pub fn default_xex(path: &Path) -> Result<Vec<u8>, String> {
    let mut f = fs::File::open(path).map_err(|e| e.to_string())?;
    let len = f.metadata().map_err(|e| e.to_string())?.len();
    // A ZArchive's data starts at offset 0 and can begin with "XEX2" too:
    // its footer decides first.
    if zar_footer(&mut f, len).is_ok() {
        return zar_default_xex(&mut f, len);
    }
    let magic = read_at(&mut f, 0, 4)?;
    match magic.as_slice() {
        b"XEX2" => {
            if len as usize > MAX_XEX {
                return Err("the executable is too large".into());
            }
            read_at(&mut f, 0, len as usize)
        }
        b"CON " | b"LIVE" | b"PIRS" => package_default_xex(path, &mut f),
        _ => crate::iso::iso_default_xex(path, MAX_XEX)
            .ok_or_else(|| "no default.xex found in the disc image".to_string()),
    }
}

// ---------------------------------------------------------------------------
// XContent packages (STFS / SVOD)
// ---------------------------------------------------------------------------

/// Header offsets (XContentHeader 0x344 bytes, then XContentMetadata).
const HEADER_SIZE: usize = 0x340;
const VOLUME_DESCRIPTOR: usize = 0x379;
const DATA_FILE_COUNT: usize = 0x39D;
const VOLUME_TYPE: usize = 0x3A9;
const TITLE_NAME: usize = 0x1691;
const TITLE_THUMBNAIL_SIZE: usize = 0x1716;
const TITLE_THUMBNAIL: usize = 0x571A;
const THUMBNAIL_MAX: usize = 0x3D00;

/// The title name and title icon (PNG) a package header carries.
pub fn package_title(path: &Path) -> Option<(Option<String>, Option<Vec<u8>>)> {
    let mut f = fs::File::open(path).ok()?;
    let header = read_at(&mut f, 0, TITLE_THUMBNAIL + THUMBNAIL_MAX).ok()?;
    if !matches!(&header[..4], b"CON " | b"LIVE" | b"PIRS") {
        return None;
    }
    let units: Vec<u16> = header[TITLE_NAME..TITLE_NAME + 0x80]
        .chunks_exact(2)
        .map(|p| u16::from_be_bytes([p[0], p[1]]))
        .take_while(|&u| u != 0)
        .collect();
    let name = String::from_utf16_lossy(&units).trim().to_string();
    let size = (be32(&header, TITLE_THUMBNAIL_SIZE) as usize).min(THUMBNAIL_MAX);
    let icon = header[TITLE_THUMBNAIL..TITLE_THUMBNAIL + size].to_vec();
    let icon = (icon.starts_with(b"\x89PNG")).then_some(icon);
    Some(((!name.is_empty()).then_some(name), icon))
}

/// A file anywhere in an STFS package (e.g. a title update's
/// `disc001/default.xexp`), by name.
#[cfg_attr(not(test), allow(dead_code))]
pub fn package_file(path: &Path, name: &str) -> Result<Vec<u8>, String> {
    let mut f = fs::File::open(path).map_err(|e| e.to_string())?;
    let header = read_at(&mut f, 0, 0x3B0)?;
    if !matches!(&header[..4], b"CON " | b"LIVE" | b"PIRS") || be32(&header, VOLUME_TYPE) != 0 {
        return Err("not an STFS package".into());
    }
    Stfs::open(&header)?.find(&mut f, name.as_bytes(), false)
}

fn package_default_xex(path: &Path, f: &mut fs::File) -> Result<Vec<u8>, String> {
    let header = read_at(f, 0, 0x3B0)?;
    match be32(&header, VOLUME_TYPE) {
        0 => Stfs::open(&header)?.default_xex(f),
        1 => {
            let count = be32(&header, DATA_FILE_COUNT) as usize;
            Svod::open(path, &header, count)?.default_xex()
        }
        other => Err(format!("unknown package volume type {other}")),
    }
}

const STFS_BLOCK: u64 = 0x1000;
const STFS_LEVELS: [u32; 3] = [170, 28_900, 4_913_000];
const STFS_END: u32 = 0xFF_FFFF;

struct Stfs {
    data_start: u64,
    read_only: bool,
    root_active: bool,
    per_table: u32,
    step: [u32; 2],
    table_block: u32,
    table_count: u32,
    total_blocks: u32,
    tables: std::collections::HashMap<u64, Vec<u8>>,
}

impl Stfs {
    fn open(header: &[u8]) -> Result<Self, String> {
        let header_size = be32(header, HEADER_SIZE) as u64;
        let d = VOLUME_DESCRIPTOR;
        let flags = header[d + 2];
        let read_only = flags & 1 != 0;
        let per_table = if read_only { 1 } else { 2 };
        Ok(Stfs {
            data_start: header_size.div_ceil(STFS_BLOCK) * STFS_BLOCK,
            read_only,
            root_active: flags & 2 != 0,
            per_table,
            step: [STFS_LEVELS[0] + per_table, STFS_LEVELS[1] + (STFS_LEVELS[0] + 1) * per_table],
            table_count: u32::from(u16::from_le_bytes([header[d + 3], header[d + 4]])),
            table_block: le24(header, d + 5),
            total_blocks: be32(header, d + 0x1C),
            tables: Default::default(),
        })
    }

    /// `StfsContainerDevice::BlockToOffset` (relative to the data start).
    fn block_offset(&self, index: u32) -> u64 {
        let mut block = u64::from(index);
        for level in STFS_LEVELS {
            block += u64::from((index + level) / level) * u64::from(self.per_table);
            if index < level {
                break;
            }
        }
        block * STFS_BLOCK
    }

    fn hash_block_number(&self, index: u32, level: usize) -> u32 {
        if level == 2 {
            return self.step[1];
        }
        if index < STFS_LEVELS[level] {
            return if level == 0 { 0 } else { self.step[level - 1] };
        }
        let mut block = (index / STFS_LEVELS[level]) * self.step[level];
        if level == 0 {
            block += ((index / STFS_LEVELS[1]) + 1) * self.per_table;
            if index < STFS_LEVELS[1] {
                return block;
            }
        }
        block + self.per_table
    }

    /// The level-0 hash entry's info word for a block (`GetBlockHash`).
    fn block_info(&mut self, f: &mut fs::File, index: u32) -> Result<u32, String> {
        let mut secondary = if self.root_active { STFS_BLOCK } else { 0 };
        let mut levels = STFS_LEVELS.iter().position(|&l| self.total_blocks < l).unwrap_or(0);
        if self.read_only {
            secondary = 0;
            levels = 0;
        }
        let mut record_info = 0;
        for level in (0..=levels).rev() {
            let offset = u64::from(self.hash_block_number(index, level)) * STFS_BLOCK;
            if !self.tables.contains_key(&offset) {
                let table = read_at(f, self.data_start + offset + secondary, STFS_BLOCK as usize)?;
                self.tables.insert(offset, table);
            }
            let record = if level >= 1 {
                (index / STFS_LEVELS[level - 1]) % STFS_LEVELS[0]
            } else {
                index % STFS_LEVELS[0]
            } as usize;
            record_info = be32(&self.tables[&offset], record * 0x18 + 0x14);
            secondary = if record_info & 0x4000_0000 != 0 { STFS_BLOCK } else { 0 };
        }
        Ok(record_info)
    }

    fn read_block(&self, f: &mut fs::File, index: u32) -> Result<Vec<u8>, String> {
        read_at(f, self.data_start + self.block_offset(index), STFS_BLOCK as usize)
    }

    fn default_xex(&mut self, f: &mut fs::File) -> Result<Vec<u8>, String> {
        self.find(f, b"default.xex", true)
    }

    /// A file by name: in the root only, or (`root_only` false) in any folder.
    fn find(&mut self, f: &mut fs::File, wanted: &[u8], root_only: bool) -> Result<Vec<u8>, String> {
        let mut block = self.table_block;
        for _ in 0..self.table_count.max(1) {
            let table = self.read_block(f, block)?;
            for entry in table.chunks_exact(0x40) {
                if entry[0] == 0 {
                    break;
                }
                let name_len = usize::from(entry[0x28] & 0x3F).min(40);
                let directory = entry[0x28] & 0x80 != 0;
                let parent = be16(entry, 0x32);
                if !directory && (!root_only || parent == 0xFFFF) && entry[..name_len].eq_ignore_ascii_case(wanted) {
                    let length = be32(entry, 0x34) as usize;
                    if length > MAX_XEX {
                        return Err("the executable is too large".into());
                    }
                    return self.read_chain(f, le24(entry, 0x2F), length);
                }
            }
            block = self.block_info(f, block)? & 0xFF_FFFF;
            if block == STFS_END {
                break;
            }
        }
        Err(format!("no {} in the package", String::from_utf8_lossy(wanted)))
    }

    fn read_chain(&mut self, f: &mut fs::File, mut block: u32, length: usize) -> Result<Vec<u8>, String> {
        let mut out = Vec::with_capacity(length);
        while out.len() < length && block != STFS_END {
            let data = self.read_block(f, block)?;
            let take = (length - out.len()).min(data.len());
            out.extend_from_slice(&data[..take]);
            block = self.block_info(f, block)? & 0xFF_FFFF;
        }
        if out.len() < length {
            return Err("the package's block chain ends early".into());
        }
        Ok(out)
    }
}

const SVOD_BLOCK: usize = 0x800;
const MEDIA_MAGIC: &[u8; 20] = b"MICROSOFT*XBOX*MEDIA";

#[derive(PartialEq)]
enum SvodLayout {
    Egdf,
    Xsf,
    Single,
    Multiple,
}

struct Svod {
    files: Vec<PathBuf>,
    layout: SvodLayout,
    base: usize,
    magic: usize,
    start_block: usize,
}

impl Svod {
    fn open(header_path: &Path, header: &[u8], count: usize) -> Result<Self, String> {
        let mut data_dir = header_path.as_os_str().to_owned();
        data_dir.push(".data");
        let mut files: Vec<PathBuf> = fs::read_dir(PathBuf::from(&data_dir))
            .map_err(|_| "the package's .data folder is missing".to_string())?
            .filter_map(|e| e.ok().map(|e| e.path()))
            .filter(|p| p.is_file())
            .collect();
        files.sort_by(|a, b| a.file_name().cmp(&b.file_name()));
        if files.len() != count || files.is_empty() {
            return Err(format!("expected {count} data files, found {}", files.len()));
        }
        let d = VOLUME_DESCRIPTOR;
        let egdf = header[d + 0x18] & 0x40 != 0;
        let start_block = le24(header, d + 0x1C) as usize;
        let mut first = fs::File::open(&files[0]).map_err(|e| e.to_string())?;
        let magic_at = |f: &mut fs::File, at: u64| read_at(f, at, 20).is_ok_and(|b| b == MEDIA_MAGIC);
        let (layout, base, magic) = if egdf {
            if !magic_at(&mut first, 0x2000) {
                return Err("damaged Games on Demand data".into());
            }
            (SvodLayout::Egdf, 0, 0x2000)
        } else if magic_at(&mut first, 0x12000) {
            (SvodLayout::Xsf, 0x10000, 0x12000)
        } else {
            let at = if count == 1 { 0xD000 } else { 0x2000 };
            if !magic_at(&mut first, at) {
                return Err("damaged Games on Demand data".into());
            }
            if files.len() == 1 {
                (SvodLayout::Single, 0xB000, 0xD000)
            } else {
                (SvodLayout::Multiple, 0, 0x2000)
            }
        };
        Ok(Svod { files, layout, base, magic, start_block })
    }

    /// `SvodContainerDevice::BlockToOffset`: (file index, address).
    fn block_offset(&self, block: usize) -> Option<(usize, usize)> {
        const HASH_BLOCK: usize = 0x1000;
        const BLOCKS_PER_L0: usize = 0x198;
        const L0_PER_L1: usize = 0xA1C4;
        const BLOCKS_PER_FILE: usize = 0x14388;
        const MAX_FILE: usize = 0xA29_0000;
        let mut true_block = block.checked_sub(self.start_block * 2)?;
        if self.layout == SvodLayout::Egdf {
            true_block += 2;
        }
        let file_block = true_block % BLOCKS_PER_FILE;
        let mut file = true_block / BLOCKS_PER_FILE;
        let l0 = file_block / BLOCKS_PER_L0 + 1;
        let l1 = l0 / L0_PER_L1 + 1;
        let mut offset = (l0 + l1) * HASH_BLOCK;
        if self.layout == SvodLayout::Single {
            offset += self.base;
        }
        let mut address = file_block * SVOD_BLOCK + offset;
        if address >= MAX_FILE {
            file += 1;
            address = address % MAX_FILE + 0x2000;
        }
        Some((file, address))
    }

    fn read(&self, files: &mut Vec<Option<fs::File>>, file: usize, at: usize, len: usize) -> Result<Vec<u8>, String> {
        let slot = files.get_mut(file).ok_or("block outside the data files")?;
        if slot.is_none() {
            *slot = Some(fs::File::open(&self.files[file]).map_err(|e| e.to_string())?);
        }
        read_at(slot.as_mut().unwrap(), at as u64, len)
    }

    fn default_xex(&self) -> Result<Vec<u8>, String> {
        let mut files: Vec<Option<fs::File>> = (0..self.files.len()).map(|_| None).collect();
        let root = self.read(&mut files, 0, self.magic + 0x14, 8)?;
        let root_block = le32(&root, 0) as usize;
        let (block, length) = self
            .find(&mut files, root_block, 0, 0)?
            .ok_or("no default.xex in the package")?;
        if length > MAX_XEX {
            return Err("the executable is too large".into());
        }
        let mut out = Vec::with_capacity(length);
        let mut index = block;
        while out.len() < length {
            let (file, at) = self.block_offset(index).ok_or("damaged block number")?;
            let take = (length - out.len()).min(SVOD_BLOCK);
            out.extend(self.read(&mut files, file, at, take)?);
            index += 1;
        }
        Ok(out)
    }

    /// Search one directory's tree (entries at 4-byte ordinals) for
    /// `default.xex` in the root: (first data block, length).
    fn find(&self, files: &mut Vec<Option<fs::File>>, block: usize, ordinal: usize, depth: u32) -> Result<Option<(usize, usize)>, String> {
        if depth > 64 {
            return Ok(None);
        }
        let byte = ordinal * 4;
        let (file, at) = self.block_offset(block + byte / SVOD_BLOCK).ok_or("damaged directory")?;
        let entry = self.read(files, file, at + byte % SVOD_BLOCK, 14)?;
        let name = self.read(files, file, at + byte % SVOD_BLOCK + 14, usize::from(entry[13]))?;
        let left = usize::from(u16::from_le_bytes([entry[0], entry[1]]));
        let right = usize::from(u16::from_le_bytes([entry[2], entry[3]]));
        if left != 0
            && let Some(hit) = self.find(files, block, left, depth + 1)?
        {
            return Ok(Some(hit));
        }
        if entry[12] & 0x10 == 0 && name.eq_ignore_ascii_case(b"default.xex") {
            return Ok(Some((le32(&entry, 4) as usize, le32(&entry, 8) as usize)));
        }
        if right != 0 {
            return self.find(files, block, right, depth + 1);
        }
        Ok(None)
    }
}

// ---------------------------------------------------------------------------
// ZArchive (.zar)
// ---------------------------------------------------------------------------

const ZAR_MAGIC: u32 = 0x169F_52D6;
const ZAR_VERSION: u32 = 0x61BF_3A01;
const ZAR_FOOTER: u64 = 144;
const ZAR_BLOCK: usize = 64 * 1024;

struct ZarFooter {
    data: (u64, u64),
    records: (u64, u64),
    names: (u64, u64),
    tree: (u64, u64),
}

fn zar_footer(f: &mut fs::File, len: u64) -> Result<ZarFooter, String> {
    if len <= ZAR_FOOTER {
        return Err("too small".into());
    }
    let b = read_at(f, len - ZAR_FOOTER, ZAR_FOOTER as usize)?;
    let u64_at = |at: usize| u64::from_be_bytes(b[at..at + 8].try_into().unwrap());
    if be32(&b, 140) != ZAR_MAGIC || be32(&b, 136) != ZAR_VERSION || u64_at(128) != len {
        return Err("not a ZArchive".into());
    }
    let section = |i: usize| -> Result<(u64, u64), String> {
        let (offset, size) = (u64_at(i * 16), u64_at(i * 16 + 8));
        if offset.checked_add(size).is_none_or(|end| end > len) {
            return Err("damaged ZArchive".into());
        }
        Ok((offset, size))
    };
    Ok(ZarFooter { data: section(0)?, records: section(1)?, names: section(2)?, tree: section(3)? })
}

fn zar_name(names: &[u8], offset: u32) -> Option<&[u8]> {
    let offset = offset as usize;
    let first = *names.get(offset)?;
    let (len, start) = if first & 0x80 != 0 {
        (usize::from(first & 0x7F) | usize::from(*names.get(offset + 1)?) << 7, offset + 2)
    } else {
        (usize::from(first), offset + 1)
    };
    names.get(start..start + len)
}

fn zar_default_xex(f: &mut fs::File, len: u64) -> Result<Vec<u8>, String> {
    let footer = zar_footer(f, len)?;
    if footer.tree.1 > 64 << 20 || footer.names.1 > 64 << 20 || footer.records.1 > 64 << 20 {
        return Err("damaged ZArchive".into());
    }
    let tree = read_at(f, footer.tree.0, footer.tree.1 as usize)?;
    let names = read_at(f, footer.names.0, footer.names.1 as usize)?;
    let records = read_at(f, footer.records.0, footer.records.1 as usize)?;
    if tree.len() < 16 || tree.len() % 16 != 0 || be32(&tree, 0) & 0x8000_0000 != 0 {
        return Err("damaged ZArchive".into());
    }
    // The root directory's children: [start, start + count).
    let (start, count) = (be32(&tree, 4) as usize, be32(&tree, 8) as usize);
    let entry = (start..start.saturating_add(count))
        .filter_map(|i| tree.get(i * 16..i * 16 + 16))
        .find(|e| {
            be32(e, 0) & 0x8000_0000 != 0
                && zar_name(&names, be32(e, 0) & 0x7FFF_FFFF).is_some_and(|n| n.eq_ignore_ascii_case(b"default.xex"))
        })
        .ok_or("no default.xex in the archive")?;
    let high = be32(entry, 12);
    let offset = u64::from(be32(entry, 4)) | u64::from(high & 0xFFFF) << 32;
    let size = (u64::from(be32(entry, 8)) | u64::from(high & 0xFFFF_0000) << 16) as usize;
    if size > MAX_XEX {
        return Err("the executable is too large".into());
    }
    let mut out = Vec::with_capacity(size);
    let mut position = offset;
    while out.len() < size {
        let block = (position / ZAR_BLOCK as u64) as usize;
        let within = (position % ZAR_BLOCK as u64) as usize;
        let data = zar_block(f, &footer, &records, block)?;
        let take = (size - out.len()).min(ZAR_BLOCK - within);
        out.extend_from_slice(data.get(within..within + take).ok_or("damaged block")?);
        position += take as u64;
    }
    Ok(out)
}

/// One decompressed 64 KiB block (`ZArchiveReader::LoadBlock`).
fn zar_block(f: &mut fs::File, footer: &ZarFooter, records: &[u8], block: usize) -> Result<Vec<u8>, String> {
    let record = records.get(block / 16 * 40..block / 16 * 40 + 40).ok_or("block outside the archive")?;
    let mut offset = u64::from_be_bytes(record[..8].try_into().unwrap());
    let sub = block % 16;
    for i in 0..sub {
        offset += u64::from(be16(record, 8 + i * 2)) + 1;
    }
    let compressed = usize::from(be16(record, 8 + sub * 2)) + 1;
    if offset + compressed as u64 > footer.data.1 {
        return Err("damaged ZArchive".into());
    }
    let raw = read_at(f, footer.data.0 + offset, compressed)?;
    if compressed == ZAR_BLOCK {
        return Ok(raw);
    }
    let mut decoder = ruzstd::decoding::StreamingDecoder::new(raw.as_slice()).map_err(|e| e.to_string())?;
    let mut out = Vec::with_capacity(ZAR_BLOCK);
    decoder.read_to_end(&mut out).map_err(|e| e.to_string())?;
    if out.len() != ZAR_BLOCK {
        return Err("damaged ZArchive block".into());
    }
    Ok(out)
}

/// Whether a file is a ZArchive (Xenia checks the magic at the very end).
pub fn is_zar(path: &Path) -> bool {
    fs::File::open(path)
        .and_then(|mut f| {
            let len = f.metadata()?.len();
            Ok(zar_footer(&mut f, len).is_ok())
        })
        .unwrap_or(false)
}
