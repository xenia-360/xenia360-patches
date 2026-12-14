//! Apply an Xbox 360 title update (`default.xexp`, an XEX2 delta patch) to a
//! game's decrypted base image, the way Xenia's `XexModule::ApplyPatch` /
//! `lzxdelta_apply_patch` do. Used by `xenia360 --dump-image` (patch making):
//! patches target the code Xenia actually runs, which includes the update.

use aes::Aes128;
use aes::cipher::{BlockDecrypt, KeyInit, generic_array::GenericArray};
use sha1::{Digest, Sha1};

/// Xbox 360 retail XEX key (same as `xex.rs`).
const RETAIL: [u8; 16] = [0x20, 0xB1, 0x85, 0xA5, 0x9D, 0x28, 0xFD, 0xC3, 0x40, 0x58, 0x3F, 0xBB, 0x08, 0x96, 0xBF, 0x91];

fn be32(b: &[u8], at: usize) -> Result<u32, String> {
    b.get(at..at + 4).map(|s| u32::from_be_bytes(s.try_into().unwrap())).ok_or_else(|| format!("read past end at {at:#x}"))
}

fn be16(b: &[u8], at: usize) -> Result<u16, String> {
    b.get(at..at + 2).map(|s| u16::from_be_bytes(s.try_into().unwrap())).ok_or_else(|| format!("read past end at {at:#x}"))
}

/// Value of optional header `key` in an XEX2 header.
fn opt(x: &[u8], key: u32) -> Result<u32, String> {
    let count = be32(x, 0x14)? as usize;
    for i in 0..count {
        if be32(x, 0x18 + i * 8)? == key {
            return be32(x, 0x1C + i * 8);
        }
    }
    Err(format!("optional header {key:#x} missing"))
}

fn aes_block(key: &[u8], data: &[u8]) -> Result<[u8; 16], String> {
    let block = data.get(..16).ok_or("short key block")?;
    let c = Aes128::new(GenericArray::from_slice(key));
    let mut b = GenericArray::clone_from_slice(block);
    c.decrypt_block(&mut b);
    Ok(b.into())
}

fn cbc(key: &[u8], data: &mut [u8]) {
    let c = Aes128::new(GenericArray::from_slice(key));
    let mut prev = [0u8; 16];
    for chunk in data.chunks_exact_mut(16) {
        let mut ct = [0u8; 16];
        ct.copy_from_slice(chunk);
        c.decrypt_block(GenericArray::from_mut_slice(chunk));
        for (b, p) in chunk.iter_mut().zip(prev) {
            *b ^= p;
        }
        prev = ct;
    }
}

fn window(size: u32) -> lzxd::WindowSize {
    use lzxd::WindowSize::*;
    match size {
        0x8000 => KB32,
        0x1_0000 => KB64,
        0x2_0000 => KB128,
        0x4_0000 => KB256,
        0x8_0000 => KB512,
        0x10_0000 => MB1,
        0x20_0000 => MB2,
        0x40_0000 => MB4,
        0x80_0000 => MB8,
        0x100_0000 => MB16,
        _ => MB32,
    }
}

/// `xex2_delta_patch` records: old_addr, new_addr, uncompressed_len u16,
/// compressed_len u16, then the patch data.
fn apply_deltas(patches: &[u8], win: u32, dest: &mut Vec<u8>) -> Result<(), String> {
    let mut at = 0usize;
    while at + 12 <= patches.len() {
        let old = be32(patches, at)? as usize;
        let new = be32(patches, at + 4)? as usize;
        let ulen = be16(patches, at + 8)? as usize;
        let clen = be16(patches, at + 10)? as usize;
        if old == 0 && new == 0 && ulen == 0 && clen == 0 {
            break;
        }
        if new + ulen > dest.len() {
            dest.resize(new + ulen, 0);
        }
        match clen {
            0 => dest[new..new + ulen].fill(0),
            1 => {
                let src = dest.get(old..old + ulen).ok_or("copy source out of range")?.to_vec();
                dest[new..new + ulen].copy_from_slice(&src);
            }
            _ => {
                let data = patches.get(at + 12..at + 12 + clen).ok_or("delta data out of range")?;
                let mut d = lzxd::Lzxd::new(window(win));
                let reference = dest.get(old..old + ulen).ok_or("delta reference out of range")?.to_vec();
                d.preload(&reference);
                let out = d.decompress_stream(data, ulen).map_err(|e| format!("LZX delta at {new:#x}: {e:?}"))?;
                dest[new..new + ulen].copy_from_slice(&out);
            }
        }
        at += 12 + if clen > 1 { clen } else { 0 };
    }
    Ok(())
}

/// The base image with the title update applied, and the updated XEX header (its import table and page
/// descriptors describe the updated code).
pub fn apply_with_header(base_xex: &[u8], base_image: &[u8], xexp: &[u8]) -> Result<(Vec<u8>, Vec<u8>), String> {
    if xexp.get(..4) != Some(b"XEX2") {
        return Err("the title update is not an XEX2 file".into());
    }
    let desc = opt(xexp, 0x5FF)? as usize;
    let ffi = opt(xexp, 0x3FF)? as usize;
    let win = be32(xexp, ffi + 8)?;
    let enc = be16(xexp, ffi + 4)?;
    let size = be32(xexp, desc)? as usize;
    let size_of_target_headers = be32(xexp, desc + 0x30)? as usize;
    let (hso, hss, hto) = (be32(xexp, desc + 0x34)? as usize, be32(xexp, desc + 0x38)? as usize, be32(xexp, desc + 0x3C)? as usize);
    let (iso, iss, ito) = (be32(xexp, desc + 0x40)? as usize, be32(xexp, desc + 0x44)? as usize, be32(xexp, desc + 0x48)? as usize);

    // Header patch on a copy of the base header (it carries the new keys and size).
    let base_header_size = be32(base_xex, 8)? as usize;
    let mut header = base_xex.get(..base_header_size).ok_or("short base XEX")?.to_vec();
    let orig_session = aes_block(&RETAIL, header.get(be32(&header, 0x10)? as usize + 0x150..).ok_or("no security info")?)?;
    let target = if size_of_target_headers != 0 { size_of_target_headers } else { hto + hss };
    if target > header.len() {
        header.resize(target, 0);
    }
    if hso != 0 {
        let src = header.get(hso..hso + hss).ok_or("header copy out of range")?.to_vec();
        header[hto..hto + hss].copy_from_slice(&src);
    }
    if target < header.len() {
        header[target..].fill(0);
    }
    apply_deltas(xexp.get(desc + 0x4C..desc + size).ok_or("short delta descriptor")?, win, &mut header)?;
    header.truncate(target.max(1));

    // Keys: the update's session key is wrapped with the base game's.
    let sec = be32(&header, 0x10)? as usize;
    let base_session = aes_block(&RETAIL, header.get(sec + 0x150..).ok_or("no patched security info")?)?;
    let psec = be32(xexp, 0x10)? as usize;
    let patch_session = aes_block(&base_session, xexp.get(psec + 0x150..).ok_or("no update security info")?)?;
    if aes_block(&base_session, xexp.get(desc + 0x20..).ok_or("short delta descriptor")?)? != orig_session {
        return Err("this title update is for a different version of the game".into());
    }
    let new_image_size = be32(&header, sec + 4)? as usize;

    // Image patch: SHA-1 chained blocks of delta records.
    let mut data = xexp.get(be32(xexp, 8)? as usize..).ok_or("short update")?.to_vec();
    if enc == 1 {
        cbc(&patch_session, &mut data);
    }
    let mut image = base_image.to_vec();
    if new_image_size > image.len() {
        image.resize(new_image_size, 0);
    }
    if iso != 0 {
        let src = image.get(iso..iso + iss).ok_or("image copy out of range")?.to_vec();
        image[ito..ito + iss].copy_from_slice(&src);
    }
    let image_target = ito + iss;
    let original = image.len();
    if image_target < original {
        image[image_target..original].fill(0);
    }
    let mut block_size = be32(xexp, ffi + 12)? as usize;
    let mut hash: [u8; 20] = xexp.get(ffi + 16..ffi + 36).ok_or("short format info")?.try_into().unwrap();
    let mut at = 0usize;
    while block_size != 0 {
        let block = data.get(at..at + block_size).ok_or("update block out of range")?;
        if Sha1::digest(block).as_slice() != hash {
            return Err("title update data is damaged (block hash mismatch)".into());
        }
        let next = be32(block, 0)? as usize;
        let next_hash: [u8; 20] = block[4..24].try_into().unwrap();
        apply_deltas(&block[24..], win, &mut image)?;
        at += block_size;
        block_size = next;
        hash = next_hash;
    }
    image.truncate(new_image_size);
    if image.get(..2) != Some(b"MZ") {
        return Err("the patched image is not valid".into());
    }
    Ok((image, header))
}

#[cfg(test)]
mod tests {
    #[test]
    fn rejects_non_xex_updates() {
        assert!(super::apply_with_header(b"", b"", b"not an update").is_err());
    }
}
