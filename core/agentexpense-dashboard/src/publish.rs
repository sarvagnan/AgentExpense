//! Writing the built files. A reader never sees half of one under `public/data/`.

use std::fs;
use std::io::Write;
use std::path::Path;
use std::thread;

use crate::Result;

type Text<'a> = Box<dyn Fn() -> Vec<u8> + Sync + 'a>;

/// One published name: its complete document and the text the browser fetches.
pub struct File<'a> {
    pub name: &'static str,
    pub document: Text<'a>,
    pub wire: Text<'a>,
}

/// What a build published, for its report.
#[derive(Debug, Default)]
pub struct Built {
    pub transactions: usize,
    pub pending: usize,
    pub gzip: usize,
    pub brotli: usize,
}

const FUEL_LOG: [&str; 3] = [
    "app/data/fuel-log.json",
    "public/data/fuel-log.json.gz",
    "public/data/fuel-log.json.br",
];

pub fn publish<const N: usize>(output: &Path, files: [Option<File<'_>>; N]) -> Result<Built> {
    for folder in ["app/data", "public/data"] {
        fs::create_dir_all(output.join(folder))?;
    }
    let files: Vec<_> = files.into_iter().flatten().collect();
    if !files.iter().any(|file| file.name == "fuel-log") {
        for path in FUEL_LOG {
            match fs::remove_file(output.join(path)) {
                Err(error) if error.kind() != std::io::ErrorKind::NotFound => {
                    return Err(error.into());
                }
                _ => {}
            }
        }
    }
    thread::scope(|scope| {
        let writing: Vec<_> = files
            .iter()
            .map(|file| {
                let document = scope.spawn(|| {
                    let path = output.join(format!("app/data/{}.json", file.name));
                    fs::write(path, (file.document)())
                });
                let packed = scope.spawn(|| pack(output, file));
                (document, packed)
            })
            .collect();
        let mut built = Built::default();
        for (document, packed) in writing {
            document.join().expect("writing panicked")?;
            let (gzip, brotli) = packed.join().expect("packing panicked")?;
            built.gzip += gzip;
            built.brotli += brotli;
        }
        Ok(built)
    })
}

/// Tailscale Serve sends files as they are, so the app fetches a gzip copy and unpacks it.
/// The server sends the Brotli copy to a browser that accepts it.
fn pack(output: &Path, file: &File<'_>) -> Result<(usize, usize)> {
    let text = (file.wire)();
    let target = |suffix| output.join(format!("public/data/{}.json.{suffix}", file.name));
    thread::scope(|scope| {
        let gzip = scope.spawn(|| replace(&target("gz"), &gzip(&text)?));
        let brotli = replace(&target("br"), &brotli(&text)?)?;
        Ok((gzip.join().expect("gzip panicked")?, brotli))
    })
}

fn gzip(text: &[u8]) -> Result<Vec<u8>> {
    let mut encoder = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::new(6));
    encoder.write_all(text)?;
    Ok(encoder.finish()?)
}

fn brotli(text: &[u8]) -> Result<Vec<u8>> {
    let parameters = brotli::enc::BrotliEncoderParams {
        quality: 6,
        size_hint: text.len(),
        ..Default::default()
    };
    let mut packed = Vec::new();
    brotli::BrotliCompress(&mut &*text, &mut packed, &parameters)?;
    Ok(packed)
}

/// The server streams these files while a save rebuilds them: replace each one whole.
fn replace(path: &Path, bytes: &[u8]) -> Result<usize> {
    let mut name = path.as_os_str().to_owned();
    name.push(format!(".{}.tmp", std::process::id()));
    let result = fs::write(&name, bytes).and_then(|()| fs::rename(&name, path));
    if result.is_err() {
        let _ = fs::remove_file(&name);
    }
    result?;
    Ok(bytes.len())
}
