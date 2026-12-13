//! Apply an Xbox 360 title update (default.xexp) to a decrypted base image,
//! as Xenia's XexModule::ApplyPatch / lzxdelta_apply_patch do.
//! usage: tutool <base.xex> <base image> <update.xexp> <out image>
use aes::cipher::{generic_array::GenericArray, BlockDecrypt, KeyInit};
use aes::Aes128;
use sha1::{Digest, Sha1};

const RETAIL: [u8; 16] = [0x20, 0xB1, 0x85, 0xA5, 0x9D, 0x28, 0xFD, 0xC3, 0x40, 0x58, 0x3F, 0xBB, 0x08, 0x96, 0xBF, 0x91];

fn be32(b: &[u8], at: usize) -> u32 { u32::from_be_bytes(b[at..at + 4].try_into().unwrap()) }
fn be16(b: &[u8], at: usize) -> u16 { u16::from_be_bytes(b[at..at + 2].try_into().unwrap()) }

fn opt(x: &[u8], key: u32) -> Option<u32> {
    (0..be32(x, 0x14) as usize).find_map(|i| (be32(x, 0x18 + i * 8) == key).then(|| be32(x, 0x1C + i * 8)))
}

fn aes_block(key: &[u8], data: &[u8]) -> [u8; 16] {
    let c = Aes128::new(GenericArray::from_slice(key));
    let mut b = GenericArray::clone_from_slice(&data[..16]);
    c.decrypt_block(&mut b);
    b.into()
}

fn cbc(key: &[u8], data: &mut [u8]) {
    let c = Aes128::new(GenericArray::from_slice(key));
    let mut prev = [0u8; 16];
    for chunk in data.chunks_exact_mut(16) {
        let mut ct = [0u8; 16];
        ct.copy_from_slice(chunk);
        c.decrypt_block(GenericArray::from_mut_slice(chunk));
        for (b, p) in chunk.iter_mut().zip(prev) { *b ^= p; }
        prev = ct;
    }
}

fn window(size: u32) -> lzxd::WindowSize {
    use lzxd::WindowSize::*;
    match size { 0x8000 => KB32, 0x1_0000 => KB64, 0x2_0000 => KB128, 0x4_0000 => KB256, 0x8_0000 => KB512,
        0x10_0000 => MB1, 0x20_0000 => MB2, 0x40_0000 => MB4, 0x80_0000 => MB8, 0x100_0000 => MB16, _ => MB32 }
}

/// xex2_delta_patch records: old_addr, new_addr, uncompressed_len u16,
/// compressed_len u16, then patch data.
fn apply_deltas(patches: &[u8], win: u32, dest: &mut Vec<u8>) -> Result<(usize, usize), String> {
    let (mut at, mut count, mut bytes) = (0usize, 0usize, 0usize);
    while at + 12 <= patches.len() {
        let old = be32(patches, at) as usize;
        let new = be32(patches, at + 4) as usize;
        let ulen = be16(patches, at + 8) as usize;
        let clen = be16(patches, at + 10) as usize;
        if old == 0 && new == 0 && ulen == 0 && clen == 0 { break; }
        if new + ulen > dest.len() { dest.resize(new + ulen, 0); }
        match clen {
            0 => dest[new..new + ulen].fill(0),
            1 => { let src = dest[old..old + ulen].to_vec(); dest[new..new + ulen].copy_from_slice(&src); }
            _ => {
                let data = &patches[at + 12..at + 12 + clen];
                let mut d = lzxd::Lzxd::new(window(win));
                let reference = dest[old..old + ulen].to_vec();
                d.preload(&reference);
                let out = d.decompress_stream(data, ulen).map_err(|e| format!("lzx at patch {count} (new {new:#x}): {e:?}"))?;
                dest[new..new + ulen].copy_from_slice(&out);
            }
        }
        count += 1; bytes += ulen;
        at += 12 + if clen > 1 { clen } else { 0 };
    }
    Ok((count, bytes))
}

fn main() {
    let a: Vec<String> = std::env::args().collect();
    let base_xex = std::fs::read(&a[1]).unwrap();
    let mut image = std::fs::read(&a[2]).unwrap();
    let xexp = std::fs::read(&a[3]).unwrap();
    assert_eq!(&xexp[..4], b"XEX2");

    let desc = opt(&xexp, 0x5FF).expect("delta descriptor") as usize;
    let ffi = opt(&xexp, 0x3FF).expect("file format") as usize;
    let win = be32(&xexp, ffi + 8);
    let enc = be16(&xexp, ffi + 4);
    let comp = be16(&xexp, ffi + 6);
    println!("xexp: window {win:#x} encryption {enc} compression {comp}");
    let size = be32(&xexp, desc) as usize;
    let size_of_target_headers = be32(&xexp, desc + 0x30) as usize;
    let (hso, hss, hto) = (be32(&xexp, desc + 0x34) as usize, be32(&xexp, desc + 0x38) as usize, be32(&xexp, desc + 0x3C) as usize);
    let (iso, iss, ito) = (be32(&xexp, desc + 0x40) as usize, be32(&xexp, desc + 0x44) as usize, be32(&xexp, desc + 0x48) as usize);
    println!("target headers {size_of_target_headers:#x}; image src {iso:#x}+{iss:#x} -> {ito:#x}");

    // Header patch on a copy of the base header.
    let base_header_size = be32(&base_xex, 8) as usize;
    let mut header = base_xex[..base_header_size].to_vec();
    let orig_session = aes_block(&RETAIL, &header[be32(&header, 0x10) as usize + 0x150..]);
    let target = if size_of_target_headers != 0 { size_of_target_headers } else { hto + hss };
    if target > header.len() { header.resize(target, 0); }
    if hso != 0 { let src = header[hso..hso + hss].to_vec(); header[hto..hto + hss].copy_from_slice(&src); }
    if target < header.len() { for b in &mut header[target..] { *b = 0; } }
    let (n, b) = apply_deltas(&xexp[desc + 0x4C..desc + size], win, &mut header).unwrap();
    header.truncate(target.max(1));
    println!("header patch: {n} records, {b} bytes");

    // Keys.
    let sec = be32(&header, 0x10) as usize;
    let base_session = aes_block(&RETAIL, &header[sec + 0x150..]);
    let psec = be32(&xexp, 0x10) as usize;
    let patch_session = aes_block(&base_session, &xexp[psec + 0x150..]);
    let test = aes_block(&base_session, &xexp[desc + 0x20..]);
    println!("image key check: {}", if test == orig_session { "ok" } else { "MISMATCH" });
    let new_image_size = be32(&header, sec + 4) as usize;
    println!("image size {:#x} -> {:#x}", image.len(), new_image_size);

    // Patch data.
    let mut data = xexp[be32(&xexp, 8) as usize..].to_vec();
    if enc == 1 { cbc(&patch_session, &mut data); }
    if new_image_size > image.len() { image.resize(new_image_size, 0); }
    if iso != 0 { let src = image[iso..iso + iss].to_vec(); image[ito..ito + iss].copy_from_slice(&src); }
    let image_target = ito + iss;
    let original = image.len();
    if image_target < original { for b in &mut image[image_target..original] { *b = 0; } }

    let mut block_size = be32(&xexp, ffi + 12) as usize;
    let mut hash: [u8; 20] = xexp[ffi + 16..ffi + 36].try_into().unwrap();
    let (mut at, mut blocks, mut records, mut bytes) = (0usize, 0, 0, 0);
    while block_size != 0 {
        let block = &data[at..at + block_size];
        assert_eq!(Sha1::digest(block).as_slice(), hash, "block {blocks} hash");
        let next = be32(block, 0) as usize;
        let next_hash: [u8; 20] = block[4..24].try_into().unwrap();
        let (n, b) = apply_deltas(&block[24..], win, &mut image).unwrap();
        records += n; bytes += b; blocks += 1;
        at += block_size; block_size = next; hash = next_hash;
    }
    image.truncate(new_image_size);
    println!("image patch: {blocks} blocks, {records} records, {bytes} bytes; MZ={}", &image[..2] == b"MZ");
    std::fs::write(&a[4], &image).unwrap();
}
