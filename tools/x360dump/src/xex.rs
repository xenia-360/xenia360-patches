// Copied from Xenia360 (src/library/xex.rs): decrypt and decompress XEX2 images.
//! The game's own SPA (achievements, title name and icon) from its
//! `default.xex`.
//!
//! Follows Xenia Canary's loader (src/xenia/cpu/xex_module.cc,
//! src/xenia/cpu/lzx.cc, src/xenia/kernel/util/xex2_info.h):
//!
//! * XEX2 header: magic, module flags, `header_size` (0x8),
//!   `security_offset` (0x10), `header_count` (0x14), then 8-byte optional
//!   headers (key, value). Keys ending in 0x00/0x01 hold their value inline,
//!   others point at it.
//! * Security info: `image_size` +0x4, `load_address` +0x110, `aes_key`
//!   +0x150. The session key is `aes_key` decrypted (AES-128, one block)
//!   with the retail key, or the devkit key (all zero) when the retail key
//!   does not produce a valid image.
//! * File format info (key 0x3FF): encryption (none / AES-128-CBC, zero IV)
//!   and compression: none, basic (data/zero-fill runs) or normal (a chain
//!   of blocks, each `[size][SHA-1 of the next block]` followed by
//!   2-byte-prefixed LZX frames, decoded with the header's window size).
//! * Resource info (key 0x2FF): 16-byte records (8-char name, address,
//!   size); the SPA is the XDBF resource, normally named after the Title ID.
//!   Its image offset is `address - base` (base = key 0x10201, else the
//!   security info's load address).

use aes::cipher::{BlockDecrypt, KeyInit, generic_array::GenericArray};
use aes::Aes128;
use sha1::{Digest, Sha1};

const HEADER_RESOURCE_INFO: u32 = 0x0000_02FF;
const HEADER_FILE_FORMAT_INFO: u32 = 0x0000_03FF;
const HEADER_IMAGE_BASE_ADDRESS: u32 = 0x0001_0201;
const HEADER_EXECUTION_INFO: u32 = 0x0004_0006;

const RETAIL_KEY: [u8; 16] = [
    0x20, 0xB1, 0x85, 0xA5, 0x9D, 0x28, 0xFD, 0xC3, 0x40, 0x58, 0x3F, 0xBB, 0x08, 0x96, 0xBF, 0x91,
];
const DEVKIT_KEY: [u8; 16] = [0; 16];

/// Images larger than this are not real executables.
const MAX_IMAGE: usize = 512 << 20;

fn be16(b: &[u8], at: usize) -> Option<u16> {
    Some(u16::from_be_bytes(b.get(at..at + 2)?.try_into().ok()?))
}

fn be32(b: &[u8], at: usize) -> Option<u32> {
    Some(u32::from_be_bytes(b.get(at..at + 4)?.try_into().ok()?))
}

struct Header<'a> {
    xex: &'a [u8],
    header_size: usize,
    security: usize,
    count: usize,
}

impl<'a> Header<'a> {
    fn parse(xex: &'a [u8]) -> Result<Self, String> {
        if xex.get(..4) != Some(b"XEX2") {
            return Err("not an XEX2 executable".into());
        }
        let header_size = be32(xex, 0x8).ok_or("truncated XEX header")? as usize;
        let security = be32(xex, 0x10).ok_or("truncated XEX header")? as usize;
        let count = be32(xex, 0x14).ok_or("truncated XEX header")? as usize;
        if header_size > xex.len() || count > 4096 || 0x18 + count * 8 > header_size {
            return Err("damaged XEX header".into());
        }
        Ok(Header { xex, header_size, security, count })
    }

    /// The raw value of an optional header (inline keys) or its offset.
    fn raw(&self, key: u32) -> Option<u32> {
        (0..self.count).find_map(|i| {
            let at = 0x18 + i * 8;
            (be32(self.xex, at)? == key).then(|| be32(self.xex, at + 4)).flatten()
        })
    }

    /// The bytes a pointing optional header refers to.
    fn data(&self, key: u32) -> Option<&'a [u8]> {
        let offset = self.raw(key)? as usize;
        self.xex.get(offset..self.header_size)
    }

    fn security(&self, at: usize, len: usize) -> Option<&'a [u8]> {
        self.xex.get(self.security.checked_add(at)?..self.security.checked_add(at + len)?)
    }
}

/// The Title ID in the execution info (for naming the SPA resource).
fn title_id(header: &Header) -> Option<u32> {
    let info = header.data(HEADER_EXECUTION_INFO)?;
    be32(info, 0xC)
}

fn decrypt_key(key: &[u8; 16], encrypted: &[u8]) -> [u8; 16] {
    let cipher = Aes128::new(GenericArray::from_slice(key));
    let mut block = GenericArray::clone_from_slice(&encrypted[..16]);
    cipher.decrypt_block(&mut block);
    block.into()
}

/// AES-128-CBC with a zero IV over whole 16-byte blocks; a trailing
/// partial block is left as it is (Xenia does the same).
fn decrypt_cbc(key: &[u8; 16], data: &mut [u8]) {
    let cipher = Aes128::new(GenericArray::from_slice(key));
    let mut previous = [0u8; 16];
    for chunk in data.chunks_exact_mut(16) {
        let mut cipher_text = [0u8; 16];
        cipher_text.copy_from_slice(chunk);
        let block = GenericArray::from_mut_slice(chunk);
        cipher.decrypt_block(block);
        for (byte, prev) in chunk.iter_mut().zip(previous) {
            *byte ^= prev;
        }
        previous = cipher_text;
    }
}

fn window(size: u32) -> Option<lzxd::WindowSize> {
    use lzxd::WindowSize::*;
    Some(match size {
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
        0x200_0000 => MB32,
        _ => return None,
    })
}

/// The loaded PE image with one session key; Err when the key is wrong or
/// the data is damaged.
fn image_with_key(header: &Header, format: &[u8], key: &[u8; 16]) -> Result<Vec<u8>, String> {
    let aes_key = header.security(0x150, 16).ok_or("truncated security info")?;
    let session = decrypt_key(key, aes_key);
    let image_size = header.security(0x4, 4).and_then(|b| be32(b, 0)).ok_or("truncated security info")? as usize;
    if image_size == 0 || image_size > MAX_IMAGE {
        return Err("implausible image size".into());
    }
    let encryption = be16(format, 4).ok_or("truncated file format info")?;
    let compression = be16(format, 6).ok_or("truncated file format info")?;
    let mut data = header.xex.get(header.header_size..).ok_or("no image data")?.to_vec();
    match encryption {
        0 => {}
        1 => decrypt_cbc(&session, &mut data),
        other => return Err(format!("unknown encryption type {other}")),
    }
    let image = match compression {
        0 => data,
        1 => {
            // Basic: (data_size, zero_size) runs; the zero runs are holes.
            let info_size = be32(format, 0).ok_or("truncated file format info")? as usize;
            let mut image = vec![0u8; image_size];
            let (mut src, mut dst) = (0usize, 0usize);
            for n in 0..info_size.saturating_sub(8) / 8 {
                let data_size = be32(format, 8 + n * 8).ok_or("truncated block table")? as usize;
                let zero_size = be32(format, 12 + n * 8).ok_or("truncated block table")? as usize;
                let from = data.get(src..src + data_size).ok_or("block outside the file")?;
                image.get_mut(dst..dst + data_size).ok_or("block outside the image")?.copy_from_slice(from);
                src += data_size;
                dst += data_size + zero_size;
            }
            image
        }
        2 => {
            let window_size = be32(format, 8).ok_or("truncated file format info")?;
            let window = window(window_size).ok_or("unsupported LZX window")?;
            let mut block_size = be32(format, 12).ok_or("truncated file format info")? as usize;
            let mut block_hash: [u8; 20] = format.get(16..36).ok_or("truncated file format info")?.try_into().unwrap();
            let mut frames: Vec<&[u8]> = Vec::new();
            let mut at = 0usize;
            while block_size != 0 {
                let block = data.get(at..at + block_size).ok_or("compressed block outside the file")?;
                if Sha1::digest(block).as_slice() != block_hash {
                    return Err("block hash mismatch".into());
                }
                let next_size = be32(block, 0).ok_or("truncated block")? as usize;
                let next_hash: [u8; 20] = block.get(4..24).ok_or("truncated block")?.try_into().unwrap();
                let mut p = 24;
                loop {
                    let chunk = be16(block, p).ok_or("truncated chunk")? as usize;
                    p += 2;
                    if chunk == 0 {
                        break;
                    }
                    frames.push(block.get(p..p + chunk).ok_or("chunk outside its block")?);
                    p += chunk;
                }
                at += block_size;
                block_size = next_size;
                block_hash = next_hash;
            }
            let mut decoder = lzxd::Lzxd::new(window);
            let mut image = Vec::with_capacity(image_size);
            for frame in frames {
                if image.len() >= image_size {
                    break;
                }
                let want = (image_size - image.len()).min(lzxd::MAX_CHUNK_SIZE);
                let out = decoder.decompress_next(frame, want).map_err(|e| format!("LZX: {e:?}"))?;
                image.extend_from_slice(out);
            }
            image.resize(image_size, 0);
            image
        }
        other => return Err(format!("unsupported compression type {other}")),
    };
    if image.get(..2) != Some(b"MZ") {
        return Err("the image has no PE header".into());
    }
    Ok(image)
}

/// The decrypted, decompressed image of an XEX2 file.
pub fn image(xex: &[u8]) -> Result<Vec<u8>, String> {
    let header = Header::parse(xex)?;
    let format = header.data(HEADER_FILE_FORMAT_INFO).ok_or("no file format info")?;
    image_with_key(&header, format, &RETAIL_KEY).or_else(|retail| {
        image_with_key(&header, format, &DEVKIT_KEY).map_err(|_| retail)
    })
}

/// The SPA (an XDBF file) the game carries as a resource.
pub fn spa(xex: &[u8]) -> Result<Vec<u8>, String> {
    let header = Header::parse(xex)?;
    let resources = header.data(HEADER_RESOURCE_INFO).ok_or("the executable has no resources")?;
    let size = be32(resources, 0).ok_or("truncated resource info")? as usize;
    let count = size.saturating_sub(4) / 16;
    let records: Vec<(String, u32, u32)> = (0..count)
        .filter_map(|i| {
            let at = 4 + i * 16;
            let name = resources.get(at..at + 8)?;
            let name = String::from_utf8_lossy(name).trim_end_matches('\0').to_string();
            Some((name, be32(resources, at + 8)?, be32(resources, at + 12)?))
        })
        .collect();
    if records.is_empty() {
        return Err("the executable has no resources".into());
    }
    let base = header
        .raw(HEADER_IMAGE_BASE_ADDRESS)
        .or_else(|| header.security(0x110, 4).and_then(|b| be32(b, 0)))
        .ok_or("no load address")?;
    let image = image(xex)?;
    let slice = |address: u32, size: u32| -> Option<&[u8]> {
        let start = address.checked_sub(base)? as usize;
        image.get(start..start.checked_add(size as usize)?)
    };
    let title = title_id(&header).map(|id| format!("{id:08X}"));
    // The resource named after the Title ID first, then any XDBF resource.
    let named = records.iter().filter(|(name, ..)| Some(name.to_ascii_uppercase()) == title);
    for (_, address, size) in named.chain(records.iter()) {
        if let Some(bytes) = slice(*address, *size)
            && bytes.get(..4) == Some(b"XDBF")
        {
            return Ok(bytes.to_vec());
        }
    }
    Err("the executable carries no achievement data".into())
}
