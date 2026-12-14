// Copied from Xenia360 (src/library/scanner.rs): locate default.xex in an Xbox 360 disc image.
use std::fs;
use std::path::Path;

/// GDFX game-partition magic (Xenia `DiscImageDevice::VerifyMagic`).
const GDFX_MAGIC: &[u8; 20] = b"MICROSOFT*XBOX*MEDIA";
/// Xbox 360 "XE sector" size (`kXESectorSize`).
const XE_SECTOR_SIZE: u64 = 2048;
/// Candidate game-partition offsets — Xenia's `likely_offsets` table
/// (`disc_image_device.cc`, `Verify`).
const GDFX_LIKELY_OFFSETS: [u64; 5] =
    [0x0000_0000, 0x0000_FB20, 0x0002_0600, 0x0208_0000, 0x0FD9_0000];
/// The FS-state sector inside the game partition ("sector 32").
const GDFX_FS_SECTOR: u64 = 32;
/// `kFileAttributeDirectory` (Xenia `vfs/entry.h`).
const GDFX_ATTR_DIRECTORY: u8 = 0x10;
/// Directory-tree recursion cap (protects against damaged/cyclic images).
const GDFX_MAX_DEPTH: u32 = 16;
/// Cap on the XEX image prefix handed to [`titleid::title_id_from_xex`].
const XEX_PREFIX_CAP: usize = 16 * 1024 * 1024;

/// Seek + bounded read; `None` on any I/O or bounds failure.
fn read_at(f: &mut fs::File, offset: u64, len: usize) -> Option<Vec<u8>> {
    use std::io::{Read, Seek, SeekFrom};
    if len == 0 {
        return Some(Vec::new());
    }
    f.seek(SeekFrom::Start(offset)).ok()?;
    let mut buf = vec![0u8; len];
    f.read_exact(&mut buf).ok()?;
    Some(buf)
}

/// One GDFX directory entry: 14-byte header + inline name, mirroring Xenia's
/// `DiscImageDevice::ReadEntry`. `node_l`/`node_r` are child *ordinals*
/// (4-byte units within the same directory buffer; 0 = absent).
struct GdfxEntry {
    node_l: u16,
    node_r: u16,
    sector: u32,
    length: u32,
    attributes: u8,
    name: Vec<u8>,
}

fn read_gdfx_entry(f: &mut fs::File, buf_abs: u64, ordinal: u16, size: u64) -> Option<GdfxEntry> {
    let p = buf_abs.checked_add(u64::from(ordinal).checked_mul(4)?)?;
    if p.checked_add(14)? > size {
        return None;
    }
    let hdr = read_at(f, p, 14)?;
    let node_l = u16::from_le_bytes(hdr[0..2].try_into().ok()?);
    let node_r = u16::from_le_bytes(hdr[2..4].try_into().ok()?);
    let sector = u32::from_le_bytes(hdr[4..8].try_into().ok()?);
    let length = u32::from_le_bytes(hdr[8..12].try_into().ok()?);
    let attributes = hdr[12];
    let name_len = usize::from(hdr[13]);
    if p.checked_add(14)?.checked_add(name_len as u64)? > size {
        return None;
    }
    let name = read_at(f, p.checked_add(14)?, name_len)?;
    Some(GdfxEntry {
        node_l,
        node_r,
        sector,
        length,
        attributes,
        name,
    })
}

/// In-order tree walk (Xenia's order: left subtree, self, directory children,
/// right subtree) searching for `default.xex`; returns its extent
/// (sector, length). Depth-capped for damaged images.
fn find_default_xex(
    f: &mut fs::File,
    game_offset: u64,
    buf_abs: u64,
    ordinal: u16,
    size: u64,
    depth: u32,
) -> Option<(u32, u32)> {
    if depth > GDFX_MAX_DEPTH {
        return None;
    }
    let entry = read_gdfx_entry(f, buf_abs, ordinal, size)?;
    if entry.node_l != 0 {
        if let Some(hit) = find_default_xex(f, game_offset, buf_abs, entry.node_l, size, depth + 1) {
            return Some(hit);
        }
    }
    if entry.name.eq_ignore_ascii_case(b"default.xex") {
        return Some((entry.sector, entry.length));
    }
    if entry.attributes & GDFX_ATTR_DIRECTORY != 0 && entry.length > 0 {
        let child_abs = game_offset.checked_add(u64::from(entry.sector).checked_mul(XE_SECTOR_SIZE)?)?;
        if child_abs.checked_add(u64::from(entry.length))? <= size {
            if let Some(hit) = find_default_xex(f, game_offset, child_abs, 0, size, depth + 1) {
                return Some(hit);
            }
        }
    }
    if entry.node_r != 0 {
        if let Some(hit) = find_default_xex(f, game_offset, buf_abs, entry.node_r, size, depth + 1) {
            return Some(hit);
        }
    }
    None
}

/// Extract the Title ID from a GDFX-format Xbox 360 disc image (`*.iso`).
///
/// Layout ported 1:1 from Xenia Canary's `src/xenia/vfs/devices/disc_image_device.cc`
/// and verified live on 2026-12-09: every ISO of the dev library yielded a
/// Title ID, and the extracted IDs matched x360db (Alan Wake → 4D530805,
/// Gears of War 2 → 4D53082D, …). Non-GDFX images (magic absent) return
/// `None`; callers fall back to the filename hint. Only a handful of small
/// seeks happen per image — safe on multi-GB files.

/// Where an ISO's `default.xex` is: the open image, the file's absolute
/// offset and its length.
fn iso_default_xex_extent(path: &Path) -> Option<(fs::File, u64, u32)> {
    let mut f = fs::File::open(path).ok()?;
    let size = f.metadata().ok()?.len();

    // 1) Locate the game partition: magic at offset + FS sector.
    let game_offset = GDFX_LIKELY_OFFSETS.iter().copied().find(|off| {
        match off.checked_add(GDFX_FS_SECTOR * XE_SECTOR_SIZE) {
            Some(at) => read_at(&mut f, at, GDFX_MAGIC.len())
                .map(|b| b.as_slice() == GDFX_MAGIC)
                .unwrap_or(false),
            None => false,
        }
    })?;

    // 2) FS state: root directory sector/size at FS_SECTOR + 20/24 (Xenia `Verify`).
    let fs_at = game_offset.checked_add(GDFX_FS_SECTOR.checked_mul(XE_SECTOR_SIZE)?)?;
    let fs = read_at(&mut f, fs_at, 32)?;
    let root_sector = u32::from_le_bytes(fs[20..24].try_into().ok()?);
    let root_size = u32::from_le_bytes(fs[24..28].try_into().ok()?);
    if root_size < 13 || root_size > 32 * 1024 * 1024 {
        return None; // Xenia: kErrorDamagedFile
    }
    let root_abs = game_offset.checked_add(u64::from(root_sector).checked_mul(XE_SECTOR_SIZE)?)?;
    if root_abs.checked_add(u64::from(root_size))? > size {
        return None;
    }

    // 3) Walk the directory tree for default.xex.
    let (sector, length) = find_default_xex(&mut f, game_offset, root_abs, 0, size, 0)?;
    let extent_abs = game_offset.checked_add(u64::from(sector).checked_mul(XE_SECTOR_SIZE)?)?;
    if extent_abs.checked_add(u64::from(length))? > size {
        return None;
    }
    Some((f, extent_abs, length))
}

/// The whole `default.xex` of a disc image (None past `cap` bytes).
pub(crate) fn iso_default_xex(path: &Path, cap: usize) -> Option<Vec<u8>> {
    let (mut f, at, length) = iso_default_xex_extent(path)?;
    if length as usize > cap {
        return None;
    }
    read_at(&mut f, at, length as usize)
}
