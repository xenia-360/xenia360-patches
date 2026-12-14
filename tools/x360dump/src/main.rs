//! x360dump: write an Xbox 360 game's decrypted code image for patch making.
//!
//!   x360dump <game file> <output image> [--title-update <package or default.xexp>]
//!
//! Writes `<output image>` (the PE the console loads; with a title update,
//! the updated code Xenia runs) and `<output image>.xex` (the matching XEX
//! header: import table and page descriptors, used for Xenia's module hash).
//! Reads the game files only. Game formats: ISO/XISO, extracted folders with
//! default.xex, Games on Demand / XBLA packages (STFS/SVOD) and ZArchive.
#![allow(dead_code)]

mod gamefile;
mod iso;
mod titleupdate;
mod xex;

use std::path::Path;

fn run(args: &[String]) -> Result<String, String> {
    let usage = "usage: x360dump <game file> <output image> [--title-update <package or default.xexp>]";
    let (game, out) = match args {
        [g, o, ..] if !g.starts_with("--") && !o.starts_with("--") => (Path::new(g), Path::new(o)),
        _ => return Err(usage.into()),
    };
    let update = match &args[2..] {
        [] => None,
        [flag, path] if flag == "--title-update" => Some(Path::new(path)),
        _ => return Err(usage.into()),
    };
    let xex = gamefile::default_xex(game)?;
    let mut image = xex::image(&xex)?;
    let mut header = xex.clone();
    let mut note = "base game";
    if let Some(update) = update {
        let raw = std::fs::read(update).map_err(|e| format!("{}: {e}", update.display()))?;
        let xexp = if raw.starts_with(b"XEX2") { raw } else { gamefile::package_file(update, "default.xexp")? };
        (image, header) = titleupdate::apply_with_header(&xex, &image, &xexp)?;
        note = "title update applied";
    }
    if let Some(dir) = out.parent().filter(|d| !d.as_os_str().is_empty()) {
        std::fs::create_dir_all(dir).map_err(|e| format!("{}: {e}", dir.display()))?;
    }
    std::fs::write(out, &image).map_err(|e| format!("{}: {e}", out.display()))?;
    let xex_out = format!("{}.xex", out.display());
    std::fs::write(&xex_out, &header).map_err(|e| format!("{xex_out}: {e}"))?;
    Ok(format!("ok: {} ({note}, {} bytes)", out.display(), image.len()))
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match run(&args) {
        Ok(msg) => println!("{msg}"),
        Err(e) => {
            eprintln!("error: {e}");
            std::process::exit(1);
        }
    }
}
