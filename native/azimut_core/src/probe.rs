//! Sondes rapides en lecture seule : en-têtes d'images et durée des médias.
//!
//! Ces fonctions ne décodent jamais le contenu. Elles lisent uniquement les en-têtes
//! nécessaires, avec des bornes strictes, et renvoient `None` au moindre doute. Le
//! repli Python (Pillow ou ffprobe) garde alors son comportement et ses messages.

use std::fs::File;
use std::io::{BufReader, Read, Seek, SeekFrom};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;

use pyo3::prelude::*;

use crate::open_regular;

type ImageProbe = (u32, u32, u16, Option<bool>);

/// Lecture positionnelle sans déplacer la position du fichier.
#[cfg(unix)]
fn positional_read(file: &File, buffer: &mut [u8], offset: u64) -> Option<usize> {
    use std::os::unix::fs::FileExt;
    file.read_at(buffer, offset).ok()
}

#[cfg(windows)]
fn positional_read(file: &File, buffer: &mut [u8], offset: u64) -> Option<usize> {
    use std::os::windows::fs::FileExt;
    file.seek_read(buffer, offset).ok()
}

#[cfg(not(any(unix, windows)))]
fn positional_read(file: &File, buffer: &mut [u8], offset: u64) -> Option<usize> {
    let mut clone = file.try_clone().ok()?;
    clone.seek(SeekFrom::Start(offset)).ok()?;
    clone.read(buffer).ok()
}

fn read_at_file(file: &File, offset: u64, buffer: &mut [u8]) -> Option<()> {
    let mut filled = 0usize;
    while filled < buffer.len() {
        let read = positional_read(file, &mut buffer[filled..], offset + filled as u64)?;
        if read == 0 {
            return None;
        }
        filled += read;
    }
    Some(())
}

fn read_at(file: &mut File, offset: u64, buffer: &mut [u8]) -> Option<()> {
    read_at_file(file, offset, buffer)
}

/// Fenêtre de lecture par thread pour les analyseurs d'images.
///
/// Les lectures rapprochées (marqueurs JPEG, blocs PNG, entrées TIFF) sont servies
/// depuis un tampon de 64 Kio rechargé à l'offset demandé par lecture positionnelle.
/// Les lectures plus grandes que la fenêtre restent directes et ne changent pas le contrat.
struct ReadWindow<'a> {
    file: &'a File,
    buffer: Vec<u8>,
    start: u64,
    len: usize,
}

impl<'a> ReadWindow<'a> {
    fn new(file: &'a File) -> Self {
        Self {
            file,
            buffer: vec![0u8; 64 * 1024],
            start: 0,
            len: 0,
        }
    }

    fn read_at(&mut self, offset: u64, target: &mut [u8]) -> Option<()> {
        if target.is_empty() {
            return Some(());
        }
        let end = offset.checked_add(target.len() as u64)?;
        let cached = offset >= self.start && end <= self.start + self.len as u64;
        if !cached {
            if target.len() > self.buffer.len() {
                return read_at_file(self.file, offset, target);
            }
            self.start = offset;
            let file = self.file;
            let buffer = &mut self.buffer;
            let mut filled = 0usize;
            while filled < buffer.len() {
                let read = positional_read(file, &mut buffer[filled..], offset + filled as u64)?;
                if read == 0 {
                    break;
                }
                filled += read;
            }
            self.len = filled;
            if self.len < target.len() {
                return None;
            }
        }
        let begin = (offset - self.start) as usize;
        target.copy_from_slice(&self.buffer[begin..begin + target.len()]);
        Some(())
    }
}

fn u16_at(data: &[u8], little: bool) -> Option<u16> {
    let bytes: [u8; 2] = data.get(..2)?.try_into().ok()?;
    Some(if little {
        u16::from_le_bytes(bytes)
    } else {
        u16::from_be_bytes(bytes)
    })
}

fn u32_at(data: &[u8], little: bool) -> Option<u32> {
    let bytes: [u8; 4] = data.get(..4)?.try_into().ok()?;
    Some(if little {
        u32::from_le_bytes(bytes)
    } else {
        u32::from_be_bytes(bytes)
    })
}

// ── Images ───────────────────────────────────────────────────────────────────

/// Orientation EXIF (tag 0x0112) d'un bloc TIFF.
///
/// `Some(None)` : TIFF valide sans orientation ; `Some(Some(o))` : orientation trouvée ;
/// `None` : structure illisible (le repli Pillow tranche).
fn tiff_orientation(data: &[u8]) -> Option<Option<u16>> {
    if data.len() < 8 {
        return None;
    }
    let little = match &data[..2] {
        b"II" => true,
        b"MM" => false,
        _ => return None,
    };
    if u16_at(&data[2..], little)? != 42 {
        return None;
    }
    let ifd = u32_at(&data[4..], little)? as usize;
    if ifd < 8 || ifd.checked_add(2)? > data.len() {
        return None;
    }
    let count = u16_at(&data[ifd..], little)? as usize;
    if count > 4096 {
        return None;
    }
    let entries_start = ifd + 2;
    let entries_end = entries_start.checked_add(count.checked_mul(12)?)?;
    if entries_end > data.len() {
        return None;
    }
    for index in 0..count {
        let offset = entries_start + index * 12;
        let tag = u16_at(&data[offset..], little)?;
        if tag != 0x0112 {
            continue;
        }
        let kind = u16_at(&data[offset + 2..], little)?;
        let amount = u32_at(&data[offset + 4..], little)?;
        if amount != 1 {
            return None;
        }
        let value = match kind {
            3 => u16_at(&data[offset + 8..], little)? as u32,
            4 => u32_at(&data[offset + 8..], little)?,
            _ => return None,
        };
        if value > u16::MAX as u32 {
            return None;
        }
        return Some(Some(value as u16));
    }
    Some(None)
}

/// Orientation extraite d'un paquet XMP, avec la même règle que Pillow :
/// `tiff:Orientation="N` ou `tiff:Orientation>N`, un seul chiffre.
fn xmp_orientation(data: &[u8]) -> Option<u16> {
    const QUOTE: &[u8] = b"tiff:Orientation=\"";
    const GT: &[u8] = b"tiff:Orientation>";
    let mut index = 0usize;
    while index < data.len() {
        let matched = if data[index..].starts_with(QUOTE) {
            Some(QUOTE.len())
        } else if data[index..].starts_with(GT) {
            Some(GT.len())
        } else {
            None
        };
        if let Some(length) = matched {
            if let Some(&byte) = data.get(index + length) {
                if byte.is_ascii_digit() {
                    return Some((byte - b'0') as u16);
                }
            }
        }
        index += 1;
    }
    None
}

/// Bloc TIFF hexadécimal du profil texte ImageMagick (`Raw profile type exif`).
fn raw_profile_orientation(text: &[u8]) -> Option<u16> {
    let text = std::str::from_utf8(text).ok()?;
    let joined: String = text.split('\n').skip(3).collect();
    let hex = joined.trim();
    if !hex.len().is_multiple_of(2) || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    let mut bytes = Vec::with_capacity(hex.len() / 2);
    let raw = hex.as_bytes();
    let mut index = 0usize;
    while index < raw.len() {
        let pair = std::str::from_utf8(&raw[index..index + 2]).ok()?;
        bytes.push(u8::from_str_radix(pair, 16).ok()?);
        index += 2;
    }
    tiff_orientation(&bytes).flatten()
}

fn is_sof(marker: u8) -> bool {
    matches!(marker, 0xC0..=0xC3 | 0xC5..=0xC7 | 0xC9..=0xCB | 0xCD..=0xCF)
}

fn parse_jpeg(file: &mut File, len: u64) -> Option<(u32, u32, u16, Option<bool>)> {
    let mut window = ReadWindow::new(file);
    let mut pos = 2u64;
    let mut width = None;
    let mut height = None;
    let mut orientation = None;
    let mut xmp_orientation_value = None;
    let mut has_mpf = false;
    let mut has_sos = false;
    let mut guard = 0u32;
    while pos + 2 <= len {
        guard += 1;
        if guard > 65_536 {
            return None;
        }
        let mut marker_bytes = [0u8; 2];
        window.read_at(pos, &mut marker_bytes)?;
        if marker_bytes[0] != 0xFF {
            return None;
        }
        let mut marker = marker_bytes[1];
        let mut marker_pos = pos + 2;
        while marker == 0xFF {
            guard += 1;
            if guard > 65_536 {
                return None;
            }
            if marker_pos >= len {
                return None;
            }
            let mut next = [0u8; 1];
            window.read_at(marker_pos, &mut next)?;
            marker = next[0];
            marker_pos += 1;
        }
        if marker == 0xDA {
            has_sos = true;
            break;
        }
        if marker == 0xD9 {
            break;
        }
        if marker == 0x01 || (0xD0..=0xD7).contains(&marker) || marker == 0xD8 {
            pos = marker_pos;
            continue;
        }
        if marker_pos + 2 > len {
            return None;
        }
        let mut length_bytes = [0u8; 2];
        window.read_at(marker_pos, &mut length_bytes)?;
        let segment_len = u16::from_be_bytes(length_bytes) as u64;
        if segment_len < 2 || marker_pos.checked_add(segment_len)? > len {
            return None;
        }
        let payload_start = marker_pos + 2;
        let payload_len = segment_len - 2;
        if marker == 0xE1 && payload_len >= 6 {
            let mut head = [0u8; 6];
            window.read_at(payload_start, &mut head)?;
            if &head == b"Exif\0\0" {
                let mut data = vec![0u8; (payload_len - 6) as usize];
                window.read_at(payload_start + 6, &mut data)?;
                let parsed = tiff_orientation(&data)?;
                if let Some(value) = parsed {
                    if orientation.is_none() {
                        orientation = Some(value);
                    }
                }
            } else if payload_len >= 29 {
                let mut data = vec![0u8; payload_len as usize];
                window.read_at(payload_start, &mut data)?;
                if data.starts_with(b"http://ns.adobe.com/xap/1.0/\0")
                    && xmp_orientation_value.is_none()
                {
                    xmp_orientation_value = xmp_orientation(&data[29..]);
                }
            }
        } else if marker == 0xE2 && payload_len >= 4 {
            let mut head = [0u8; 4];
            window.read_at(payload_start, &mut head)?;
            if &head == b"MPF\0" {
                has_mpf = true;
            }
        } else if is_sof(marker) {
            if payload_len < 5 {
                return None;
            }
            let mut sof = [0u8; 5];
            window.read_at(payload_start, &mut sof)?;
            let h = u16::from_be_bytes([sof[1], sof[2]]) as u32;
            let w = u16::from_be_bytes([sof[3], sof[4]]) as u32;
            if w == 0 || h == 0 {
                return None;
            }
            width = Some(w);
            height = Some(h);
        }
        pos = marker_pos.checked_add(segment_len)?;
    }
    if !has_sos {
        return None;
    }
    Some((
        width?,
        height?,
        orientation.or(xmp_orientation_value).unwrap_or(1),
        if has_mpf { None } else { Some(false) },
    ))
}

fn parse_png(file: &mut File, len: u64) -> Option<(u32, u32, u16, Option<bool>)> {
    let mut window = ReadWindow::new(file);
    let mut signature = [0u8; 8];
    window.read_at(0, &mut signature)?;
    if signature != [137, 80, 78, 71, 13, 10, 26, 10] {
        return None;
    }
    let mut pos = 8u64;
    let mut width = None;
    let mut height = None;
    let mut orientation = None;
    let mut xmp_orientation_value = None;
    let mut raw_orientation_value = None;
    let mut has_exif_chunk = false;
    let mut animated = None;
    let mut expected_frames = 0u32;
    let mut fctl_count = 0u32;
    let mut iend_seen = false;
    let mut guard = 0u32;
    while pos + 12 <= len {
        guard += 1;
        if guard > 100_000 {
            return None;
        }
        let mut header = [0u8; 8];
        window.read_at(pos, &mut header)?;
        let chunk_len = u32::from_be_bytes([header[0], header[1], header[2], header[3]]) as u64;
        let chunk_type = &header[4..8];
        let data_start = pos + 8;
        let data_end = data_start.checked_add(chunk_len)?;
        if data_end.checked_add(4)? > len {
            return None;
        }
        if chunk_type == b"IHDR" {
            if chunk_len != 13 {
                return None;
            }
            let mut data = [0u8; 13];
            window.read_at(data_start, &mut data)?;
            let w = u32::from_be_bytes([data[0], data[1], data[2], data[3]]);
            let h = u32::from_be_bytes([data[4], data[5], data[6], data[7]]);
            if w == 0 || h == 0 {
                return None;
            }
            width = Some(w);
            height = Some(h);
        } else if chunk_type == b"acTL" {
            if chunk_len < 8 || animated.is_some() {
                return None;
            }
            let mut data = [0u8; 8];
            window.read_at(data_start, &mut data)?;
            let frames = u32::from_be_bytes([data[0], data[1], data[2], data[3]]);
            if frames == 0 {
                return None;
            }
            expected_frames = frames;
            animated = Some(frames > 1);
        } else if chunk_type == b"fcTL" {
            if chunk_len != 26 {
                return None;
            }
            fctl_count = fctl_count.checked_add(1)?;
        } else if chunk_type == b"eXIf" {
            if chunk_len > 1_048_576 {
                return None;
            }
            let mut data = vec![0u8; chunk_len as usize];
            window.read_at(data_start, &mut data)?;
            let tiff = if data.starts_with(b"Exif\0\0") {
                &data[6..]
            } else {
                &data[..]
            };
            has_exif_chunk = true;
            let parsed = tiff_orientation(tiff)?;
            if let Some(value) = parsed {
                if orientation.is_none() {
                    orientation = Some(value);
                }
            }
        } else if chunk_type == b"tEXt" || chunk_type == b"iTXt" {
            if chunk_len > 1_048_576 {
                return None;
            }
            let mut data = vec![0u8; chunk_len as usize];
            window.read_at(data_start, &mut data)?;
            let (key, value) = if chunk_type == b"tEXt" {
                let zero = data.iter().position(|&b| b == 0)?;
                (&data[..zero], &data[zero + 1..])
            } else {
                let zero = data.iter().position(|&b| b == 0)?;
                let key = &data[..zero];
                let rest = data.get(zero + 1..)?;
                let compressed = *rest.first()?;
                if compressed != 0 {
                    if key == b"XML:com.adobe.xmp" || key == b"Raw profile type exif" {
                        return None;
                    }
                    continue;
                }
                let lang_end = rest.get(2..)?.iter().position(|&b| b == 0)?;
                let after_lang = rest.get(2 + lang_end + 1..)?;
                let trans_end = after_lang.iter().position(|&b| b == 0)?;
                (key, after_lang.get(trans_end + 1..)?)
            };
            if key == b"XML:com.adobe.xmp" && xmp_orientation_value.is_none() {
                xmp_orientation_value = xmp_orientation(value);
            } else if key == b"Raw profile type exif" && raw_orientation_value.is_none() {
                raw_orientation_value = raw_profile_orientation(value);
            }
        } else if chunk_type == b"zTXt" {
            // Texte compressé : le repli Pillow lit ces blocs, on ne prend pas de risque.
            return None;
        } else if chunk_type == b"IEND" {
            if chunk_len != 0 {
                return None;
            }
            iend_seen = true;
            break;
        }
        pos = data_end.checked_add(4)?;
    }
    if !iend_seen {
        return None;
    }
    let w = width?;
    let h = height?;
    let is_animated = animated.unwrap_or(false);
    if is_animated && fctl_count < expected_frames {
        return None;
    }
    let parsed_orientation = orientation
        .or(if has_exif_chunk {
            None
        } else {
            raw_orientation_value
        })
        .or(xmp_orientation_value)
        .unwrap_or(1);
    Some((w, h, parsed_orientation, Some(is_animated)))
}

/// Saute les sous-blocs GIF jusqu'au terminateur (octet 0), via un lecteur tamponné.
///
/// Les petits sous-blocs sont consommés dans le tampon de `BufReader` sans appel système
/// par bloc ; les gros blocs sont sautés par `seek`. Un GIF forgé de millions de petits
/// blocs coûte donc un parcours mémoire, pas des millions de `lseek`/`read`.
fn skip_gif_subblocks<R: Read + Seek>(reader: &mut R, mut pos: u64, len: u64) -> Option<u64> {
    let mut discard = [0u8; 256];
    let mut blocks = 0u64;
    loop {
        if pos >= len {
            return None;
        }
        blocks += 1;
        if blocks > MAX_GIF_BLOCKS {
            return None;
        }
        let mut size = [0u8; 1];
        reader.read_exact(&mut size).ok()?;
        pos += 1;
        let amount = size[0] as u64;
        if amount == 0 {
            return Some(pos);
        }
        let next = pos.checked_add(amount)?;
        if next > len {
            return None;
        }
        if amount <= discard.len() as u64 {
            reader.read_exact(&mut discard[..amount as usize]).ok()?;
        } else {
            reader.seek(SeekFrom::Current(amount as i64)).ok()?;
        }
        pos = next;
    }
}

fn skip_gif_bytes<R: Read>(reader: &mut R, mut amount: u64) -> Option<()> {
    let mut discard = [0u8; 768];
    while amount > 0 {
        let chunk = amount.min(discard.len() as u64) as usize;
        reader.read_exact(&mut discard[..chunk]).ok()?;
        amount -= chunk as u64;
    }
    Some(())
}

/// Nombre maximal de blocs (images et extensions) lus dans un GIF.
/// Une animation réelle reste très loin de cette borne ; au-delà, l'en-tête est refusé
/// pour qu'un fichier forgé ne retienne pas un thread de sonde trop longtemps.
const MAX_GIF_BLOCKS: u64 = 1_000_000;

fn parse_gif(file: &mut File, len: u64) -> Option<(u32, u32, u16, Option<bool>)> {
    file.seek(SeekFrom::Start(0)).ok()?;
    let mut reader = BufReader::with_capacity(8192, file);
    let mut head = [0u8; 13];
    reader.read_exact(&mut head).ok()?;
    if &head[..6] != b"GIF87a" && &head[..6] != b"GIF89a" {
        return None;
    }
    let width = u16::from_le_bytes([head[6], head[7]]) as u32;
    let height = u16::from_le_bytes([head[8], head[9]]) as u32;
    if width == 0 || height == 0 {
        return None;
    }
    let packed = head[10];
    let mut pos = 13u64;
    if packed & 0x80 != 0 {
        let table = 3u64 * (1u64 << ((packed & 0x07) + 1));
        pos = pos.checked_add(table)?;
        if pos > len {
            return None;
        }
        skip_gif_bytes(&mut reader, table)?;
    }
    let mut frames = 0u32;
    let mut guard = 0u64;
    let mut trailer_seen = false;
    while pos < len {
        guard += 1;
        if guard > MAX_GIF_BLOCKS {
            return None;
        }
        let mut tag = [0u8; 1];
        reader.read_exact(&mut tag).ok()?;
        pos += 1;
        match tag[0] {
            0x3B => {
                trailer_seen = true;
                break;
            }
            0x2C => {
                if pos + 9 > len {
                    return None;
                }
                let mut descriptor = [0u8; 9];
                reader.read_exact(&mut descriptor).ok()?;
                pos += 9;
                let local = descriptor[8];
                if local & 0x80 != 0 {
                    let table = 3u64 * (1u64 << ((local & 0x07) + 1));
                    pos = pos.checked_add(table)?;
                    if pos > len {
                        return None;
                    }
                    skip_gif_bytes(&mut reader, table)?;
                }
                if pos >= len {
                    return None;
                }
                let mut minimum_code_size = [0u8; 1];
                reader.read_exact(&mut minimum_code_size).ok()?;
                pos += 1; // taille minimale du code LZW
                pos = skip_gif_subblocks(&mut reader, pos, len)?;
                frames = frames.checked_add(1)?;
            }
            0x21 => {
                if pos >= len {
                    return None;
                }
                let mut label = [0u8; 1];
                reader.read_exact(&mut label).ok()?;
                pos += 1; // étiquette d'extension
                pos = skip_gif_subblocks(&mut reader, pos, len)?;
            }
            _ => return None,
        }
    }
    if !trailer_seen || frames == 0 {
        return None;
    }
    Some((width, height, 1, Some(frames > 1)))
}

fn parse_bmp(file: &mut File, len: u64) -> Option<(u32, u32, u16, Option<bool>)> {
    if len < 26 {
        return None;
    }
    let mut head = [0u8; 26];
    read_at(file, 0, &mut head)?;
    if &head[..2] != b"BM" {
        return None;
    }
    let dib = u32::from_le_bytes([head[14], head[15], head[16], head[17]]);
    let (width, height) = if dib == 12 {
        (
            u16::from_le_bytes([head[18], head[19]]) as i64,
            u16::from_le_bytes([head[20], head[21]]) as i64,
        )
    } else if dib >= 40 {
        (
            i32::from_le_bytes([head[18], head[19], head[20], head[21]]) as i64,
            i32::from_le_bytes([head[22], head[23], head[24], head[25]]) as i64,
        )
    } else {
        return None;
    };
    if width <= 0 || height == 0 || height == i64::MIN {
        return None;
    }
    let height = height.abs();
    if width > u32::MAX as i64 || height > u32::MAX as i64 {
        return None;
    }
    Some((width as u32, height as u32, 1, Some(false)))
}

fn parse_webp(file: &mut File, len: u64) -> Option<(u32, u32, u16, Option<bool>)> {
    if len < 12 {
        return None;
    }
    let mut head = [0u8; 12];
    read_at(file, 0, &mut head)?;
    if &head[..4] != b"RIFF" || &head[8..12] != b"WEBP" {
        return None;
    }
    let riff_end = 8u64.checked_add(u32_at(&head[4..], true)? as u64)?;
    if riff_end < 12 || riff_end > len {
        return None;
    }
    let mut pos = 12u64;
    let mut width = None;
    let mut height = None;
    let mut orientation = None;
    let mut xmp_orientation_value = None;
    let mut animated = None;
    let mut has_image = false;
    let mut has_anim = false;
    let mut has_anmf = false;
    let mut guard = 0u32;
    while pos + 8 <= riff_end {
        guard += 1;
        if guard > 100_000 {
            return None;
        }
        let mut chunk = [0u8; 8];
        read_at(file, pos, &mut chunk)?;
        let fourcc = &chunk[..4];
        let size = u32::from_le_bytes([chunk[4], chunk[5], chunk[6], chunk[7]]) as u64;
        let data_start = pos + 8;
        let data_end = data_start.checked_add(size)?;
        if data_end > riff_end {
            return None;
        }
        if fourcc == b"VP8X" {
            if size < 10 {
                return None;
            }
            let mut data = [0u8; 10];
            read_at(file, data_start, &mut data)?;
            let w = 1 + (data[4] as u32 | (data[5] as u32) << 8 | (data[6] as u32) << 16);
            let h = 1 + (data[7] as u32 | (data[8] as u32) << 8 | (data[9] as u32) << 16);
            if w == 0 || h == 0 {
                return None;
            }
            width = Some(w);
            height = Some(h);
            animated = Some(data[0] & 0x02 != 0);
        } else if fourcc == b"VP8 " {
            if size < 10 {
                return None;
            }
            let mut data = [0u8; 10];
            read_at(file, data_start, &mut data)?;
            if data[3] != 0x9D || data[4] != 0x01 || data[5] != 0x2A {
                return None;
            }
            let w = (u16::from_le_bytes([data[6], data[7]]) & 0x3FFF) as u32;
            let h = (u16::from_le_bytes([data[8], data[9]]) & 0x3FFF) as u32;
            if w == 0 || h == 0 {
                return None;
            }
            if width.is_none() {
                width = Some(w);
                height = Some(h);
            }
            has_image = true;
            if animated.is_none() {
                animated = Some(false);
            }
        } else if fourcc == b"VP8L" {
            if size < 5 {
                return None;
            }
            let mut data = [0u8; 5];
            read_at(file, data_start, &mut data)?;
            if data[0] != 0x2F {
                return None;
            }
            let bits = u32::from_le_bytes([data[1], data[2], data[3], data[4]]);
            let w = (bits & 0x3FFF) + 1;
            let h = ((bits >> 14) & 0x3FFF) + 1;
            if width.is_none() {
                width = Some(w);
                height = Some(h);
            }
            has_image = true;
            if animated.is_none() {
                animated = Some(false);
            }
        } else if fourcc == b"ANIM" {
            if size < 6 || has_anim {
                return None;
            }
            has_anim = true;
        } else if fourcc == b"ANMF" {
            if size < 16 {
                return None;
            }
            has_anmf = true;
        } else if fourcc == b"EXIF" {
            if size > 1_048_576 {
                return None;
            }
            let mut data = vec![0u8; size as usize];
            read_at(file, data_start, &mut data)?;
            let tiff = if data.starts_with(b"Exif\0\0") {
                &data[6..]
            } else {
                &data[..]
            };
            let parsed = tiff_orientation(tiff)?;
            if let Some(value) = parsed {
                if orientation.is_none() {
                    orientation = Some(value);
                }
            }
        } else if fourcc == b"XMP " {
            if size > 4_194_304 {
                return None;
            }
            let mut data = vec![0u8; size as usize];
            read_at(file, data_start, &mut data)?;
            if xmp_orientation_value.is_none() {
                xmp_orientation_value = xmp_orientation(&data);
            }
        }
        pos = data_end.checked_add(size & 1)?;
        if pos > riff_end {
            return None;
        }
    }
    if pos != riff_end {
        return None;
    }
    let w = width?;
    let h = height?;
    let is_animated = animated.unwrap_or(false);
    if is_animated {
        if !has_anim || !has_anmf {
            return None;
        }
    } else if !has_image {
        return None;
    }
    Some((
        w,
        h,
        orientation.or(xmp_orientation_value).unwrap_or(1),
        Some(is_animated),
    ))
}

fn parse_tiff(file: &mut File, len: u64) -> Option<(u32, u32, u16, Option<bool>)> {
    if len < 8 {
        return None;
    }
    let mut head = [0u8; 8];
    read_at(file, 0, &mut head)?;
    let little = match &head[..2] {
        b"II" => true,
        b"MM" => false,
        _ => return None,
    };
    if u16_at(&head[2..], little)? != 42 {
        return None;
    }
    let ifd = u32_at(&head[4..], little)? as u64;
    if ifd < 8 || ifd.checked_add(2)? > len {
        return None;
    }
    let mut count_bytes = [0u8; 2];
    read_at(file, ifd, &mut count_bytes)?;
    let count = u16_at(&count_bytes, little)? as u64;
    if count > 4096 {
        return None;
    }
    let entries_start = ifd + 2;
    let entries_bytes = count.checked_mul(12)?;
    let entries_end = entries_start.checked_add(entries_bytes)?;
    if entries_end > len {
        return None;
    }
    let mut entries = vec![0u8; entries_bytes as usize];
    read_at(file, entries_start, &mut entries)?;
    let mut width = None;
    let mut height = None;
    let mut orientation = None;
    for index in 0..count as usize {
        let offset = index * 12;
        let tag = u16_at(&entries[offset..], little)?;
        let kind = u16_at(&entries[offset + 2..], little)?;
        let amount = u32_at(&entries[offset + 4..], little)?;
        if amount != 1 {
            continue;
        }
        let value = match kind {
            3 => u16_at(&entries[offset + 8..], little)? as u32,
            4 => u32_at(&entries[offset + 8..], little)?,
            _ => continue,
        };
        match tag {
            0x0100 => width = Some(value),
            0x0101 => height = Some(value),
            0x0112 => {
                if value > u16::MAX as u32 {
                    return None;
                }
                orientation = Some(value as u16);
            }
            _ => {}
        }
    }
    let w = width?;
    let h = height?;
    if w == 0 || h == 0 {
        return None;
    }
    let mut next_bytes = [0u8; 4];
    read_at(file, entries_end, &mut next_bytes)?;
    let next = u32_at(&next_bytes, little)? as u64;
    if next != 0 {
        if next < 8 || next.checked_add(2)? > len {
            return None;
        }
        let mut next_count_bytes = [0u8; 2];
        read_at(file, next, &mut next_count_bytes)?;
        let next_count = u16_at(&next_count_bytes, little)? as u64;
        if next_count == 0 || next_count > 4096 {
            return None;
        }
        let next_entries_end = next
            .checked_add(2)?
            .checked_add(next_count.checked_mul(12)?)?;
        if next_entries_end > len {
            return None;
        }
    }
    Some((w, h, orientation.unwrap_or(1), Some(next != 0)))
}

/// Exécute `work` sur `count` indices, sur plusieurs threads et hors GIL.
///
/// Chaque résultat est `None` si le travail a échoué ou paniqué : la sonde ne lève
/// jamais d'exception pour un fichier, l'appelant garde son repli fichier par fichier.
fn parallel_probe<T: Send>(
    py: Python<'_>,
    count: usize,
    workers: usize,
    cancel: Option<&Bound<'_, PyAny>>,
    work: impl Fn(usize) -> Option<T> + Sync,
) -> PyResult<Option<Vec<Option<T>>>> {
    if count == 0 {
        return Ok(Some(Vec::new()));
    }
    let cancellation = crate::CancelShared::new(cancel);
    if cancellation.check() {
        if let Some(error) = cancellation.take_error() {
            return Err(error);
        }
        return Ok(None);
    }
    let available = std::thread::available_parallelism()
        .map(|value| value.get())
        .unwrap_or(1);
    // Un appelant peut demander plus de threads que la machine n'en supporte : borner
    // évite un échec de création de threads sur de très gros lots.
    let thread_count = crate::bounded_threads(workers, count, available);
    let next = AtomicUsize::new(0);
    let results: Vec<Mutex<Option<T>>> = (0..count).map(|_| Mutex::new(None)).collect();
    py.detach(|| {
        let next_ref = &next;
        let results_ref = &results;
        let work_ref = &work;
        let cancellation_ref = &cancellation;
        let worker = || loop {
            if cancellation_ref.check() {
                break;
            }
            let index = next_ref.fetch_add(1, Ordering::Relaxed);
            if index >= count {
                break;
            }
            let value = catch_unwind(AssertUnwindSafe(|| work_ref(index)))
                .ok()
                .flatten();
            if let Ok(mut slot) = results_ref[index].lock() {
                *slot = value;
            }
            if cancellation_ref.is_cancelled() {
                break;
            }
        };
        if thread_count <= 1 {
            let _ = catch_unwind(AssertUnwindSafe(worker));
        } else {
            std::thread::scope(|scope| {
                let mut handles = Vec::with_capacity(thread_count);
                for _ in 0..thread_count {
                    // Création faillible : si le système refuse un thread, les autres
                    // (ou le thread courant) traitent la file.
                    match std::thread::Builder::new()
                        .name("azimut-probe".into())
                        .spawn_scoped(scope, worker)
                    {
                        Ok(handle) => handles.push(handle),
                        Err(_) => break,
                    }
                }
                if handles.is_empty() {
                    let _ = catch_unwind(AssertUnwindSafe(worker));
                }
                for handle in handles {
                    let _ = handle.join();
                }
            });
        }
    });
    if let Some(error) = cancellation.take_error() {
        return Err(error);
    }
    if cancellation.is_cancelled() {
        return Ok(None);
    }
    Ok(Some(
        results
            .into_iter()
            .map(|slot| slot.into_inner().ok().flatten())
            .collect(),
    ))
}

fn image_probe_path(path: &str) -> Option<ImageProbe> {
    let (mut file, len) = open_regular(path).ok()?;
    if len < 4 {
        return None;
    }
    let mut magic = [0u8; 12];
    let amount = len.min(12) as usize;
    read_at(&mut file, 0, &mut magic[..amount])?;
    if amount >= 2 && magic[0] == 0xFF && magic[1] == 0xD8 {
        return parse_jpeg(&mut file, len);
    }
    if amount >= 8 && magic[..8] == [137, 80, 78, 71, 13, 10, 26, 10] {
        return parse_png(&mut file, len);
    }
    if amount >= 6 && (&magic[..6] == b"GIF87a" || &magic[..6] == b"GIF89a") {
        return parse_gif(&mut file, len);
    }
    if amount >= 2 && &magic[..2] == b"BM" {
        return parse_bmp(&mut file, len);
    }
    if amount >= 12 && &magic[..4] == b"RIFF" && &magic[8..12] == b"WEBP" {
        return parse_webp(&mut file, len);
    }
    if amount >= 4 && (&magic[..4] == b"II*\0" || &magic[..4] == b"MM\0*") {
        return parse_tiff(&mut file, len);
    }
    None
}

/// Dimensions, orientation EXIF et caractère multi-images d'une image.
///
/// Retourne `(largeur, hauteur, orientation, multi_images)` ou `None` si le format
/// n'est pas pris en charge, si le fichier n'est pas régulier ou si l'en-tête est
/// douteux. `multi_images` vaut `None` quand l'information n'est pas connue.
#[pyfunction]
pub fn image_probe(py: Python<'_>, path: &str) -> Option<ImageProbe> {
    py.detach(|| image_probe_path(path))
}

/// Sonde plusieurs images en parallèle hors GIL ; `None` pour chaque chemin en échec.
///
/// Avec `cancel`, le lot est traité en un appel ; une annulation renvoie `None` et
/// une exception du rappel remonte après l'arrêt des threads.
#[pyfunction]
#[pyo3(signature = (paths, workers=0, cancel=None))]
pub fn image_probe_many(
    py: Python<'_>,
    paths: Vec<String>,
    workers: usize,
    cancel: Option<&Bound<'_, PyAny>>,
) -> PyResult<Option<Vec<Option<ImageProbe>>>> {
    parallel_probe(py, paths.len(), workers, cancel, |index| {
        image_probe_path(&paths[index])
    })
}

// ── Durée des médias ─────────────────────────────────────────────────────────

fn parse_mp4_duration(file: &mut File, len: u64) -> Option<f64> {
    let mut pos = 0u64;
    let mut guard = 0u32;
    while pos + 8 <= len {
        guard += 1;
        if guard > 4096 {
            return None;
        }
        let mut header = [0u8; 8];
        read_at(file, pos, &mut header)?;
        let size32 = u32::from_be_bytes([header[0], header[1], header[2], header[3]]) as u64;
        let kind = &header[4..8];
        let (header_len, size) = if size32 == 1 {
            if pos + 16 > len {
                return None;
            }
            let mut extended = [0u8; 8];
            read_at(file, pos + 8, &mut extended)?;
            (16u64, u64::from_be_bytes(extended))
        } else if size32 == 0 {
            (8u64, len - pos)
        } else {
            (8u64, size32)
        };
        if size < header_len {
            return None;
        }
        let end = pos.checked_add(size)?;
        if end > len {
            return None;
        }
        if kind == b"moov" {
            return parse_moov(file, pos + header_len, end);
        }
        if end <= pos {
            return None;
        }
        pos = end;
    }
    None
}

fn parse_moov(file: &mut File, mut pos: u64, end: u64) -> Option<f64> {
    let mut guard = 0u32;
    let mut mvhd_duration = None;
    let mut has_track = false;
    let mut has_mvex = false;
    while pos + 8 <= end {
        guard += 1;
        if guard > 65_536 {
            return None;
        }
        let mut header = [0u8; 8];
        read_at(file, pos, &mut header)?;
        let size32 = u32::from_be_bytes([header[0], header[1], header[2], header[3]]) as u64;
        let kind = &header[4..8];
        let (header_len, size) = if size32 == 1 {
            if pos + 16 > end {
                return None;
            }
            let mut extended = [0u8; 8];
            read_at(file, pos + 8, &mut extended)?;
            (16u64, u64::from_be_bytes(extended))
        } else if size32 == 0 {
            (8u64, end - pos)
        } else {
            (8u64, size32)
        };
        if size < header_len {
            return None;
        }
        let box_end = pos.checked_add(size)?;
        if box_end > end {
            return None;
        }
        if kind == b"mvhd" {
            let payload = box_end - (pos + header_len);
            if payload < 20 {
                return None;
            }
            let mut data = [0u8; 32];
            let amount = payload.min(32) as usize;
            read_at(file, pos + header_len, &mut data[..amount])?;
            let version = data[0];
            let (timescale, duration) = if version == 0 {
                if amount < 20 {
                    return None;
                }
                (
                    u32::from_be_bytes([data[12], data[13], data[14], data[15]]) as u64,
                    u32::from_be_bytes([data[16], data[17], data[18], data[19]]) as u64,
                )
            } else if version == 1 {
                if amount < 32 {
                    return None;
                }
                (
                    u32::from_be_bytes([data[20], data[21], data[22], data[23]]) as u64,
                    u64::from_be_bytes([
                        data[24], data[25], data[26], data[27], data[28], data[29], data[30],
                        data[31],
                    ]),
                )
            } else {
                return None;
            };
            if timescale == 0 || duration == 0 {
                return None;
            }
            if (version == 0 && duration == u32::MAX as u64)
                || (version == 1 && duration == u64::MAX)
            {
                return None;
            }
            let seconds = duration as f64 / timescale as f64;
            if !seconds.is_finite() || seconds <= 0.0 {
                return None;
            }
            mvhd_duration = Some(seconds);
        } else if kind == b"trak" {
            has_track = true;
        } else if kind == b"mvex" {
            has_mvex = true;
        }
        if box_end <= pos {
            return None;
        }
        pos = box_end;
    }
    if pos != end || !has_track || has_mvex {
        return None;
    }
    mvhd_duration
}

fn read_vint(
    file: &mut File,
    pos: u64,
    len: u64,
    keep_marker: bool,
    max_len: usize,
) -> Option<(u64, usize)> {
    if pos >= len {
        return None;
    }
    let mut first = [0u8; 1];
    read_at(file, pos, &mut first)?;
    let byte = first[0];
    if byte == 0 {
        return None;
    }
    let amount = byte.leading_zeros() as usize + 1;
    if amount > max_len || amount > 8 || pos.checked_add(amount as u64)? > len {
        return None;
    }
    let mut bytes = [0u8; 8];
    read_at(file, pos, &mut bytes[..amount])?;
    let mask = if amount == 8 { 0u8 } else { 0xFFu8 >> amount };
    let mut value = if keep_marker {
        bytes[0] as u64
    } else {
        (bytes[0] & mask) as u64
    };
    for byte in &bytes[1..amount] {
        value = (value << 8) | *byte as u64;
    }
    Some((value, amount))
}

fn unknown_vint(value: u64, amount: usize) -> bool {
    let all_ones = if amount >= 8 {
        (1u64 << 56) - 1
    } else {
        (1u64 << (7 * amount)) - 1
    };
    value == all_ones
}

fn parse_ebml_info(file: &mut File, mut pos: u64, end: u64) -> Option<f64> {
    let mut scale = 1_000_000u64;
    let mut duration = None;
    let mut guard = 0u32;
    while pos + 2 <= end {
        guard += 1;
        if guard > 4096 {
            return None;
        }
        let (id, id_len) = read_vint(file, pos, end, true, 4)?;
        let (size, size_len) = read_vint(file, pos + id_len as u64, end, false, 8)?;
        if unknown_vint(size, size_len) {
            return None;
        }
        let data_start = pos + (id_len + size_len) as u64;
        let data_end = data_start.checked_add(size)?;
        if data_end > end {
            return None;
        }
        if id == 0x2AD7B1 {
            if size == 0 || size > 8 {
                return None;
            }
            let mut bytes = [0u8; 8];
            read_at(file, data_start, &mut bytes[..size as usize])?;
            let mut value = 0u64;
            for byte in &bytes[..size as usize] {
                value = (value << 8) | *byte as u64;
            }
            if value == 0 {
                return None;
            }
            scale = value;
        } else if id == 0x4489 {
            if size == 4 {
                let mut bytes = [0u8; 4];
                read_at(file, data_start, &mut bytes)?;
                duration = Some(f32::from_be_bytes(bytes) as f64);
            } else if size == 8 {
                let mut bytes = [0u8; 8];
                read_at(file, data_start, &mut bytes)?;
                duration = Some(f64::from_be_bytes(bytes));
            } else {
                return None;
            }
        }
        if data_end <= pos {
            return None;
        }
        pos = data_end;
    }
    let value = duration?;
    if !value.is_finite() || value <= 0.0 {
        return None;
    }
    let seconds = value * scale as f64 / 1_000_000_000.0;
    (seconds.is_finite() && seconds > 0.0).then_some(seconds)
}

fn parse_ebml_segment(file: &mut File, mut pos: u64, end: u64) -> Option<f64> {
    let mut guard = 0u32;
    let mut info_duration = None;
    let mut has_tracks = false;
    while pos + 2 <= end {
        guard += 1;
        if guard > 100_000 {
            return None;
        }
        let (id, id_len) = read_vint(file, pos, end, true, 4)?;
        let (size, size_len) = read_vint(file, pos + id_len as u64, end, false, 8)?;
        if unknown_vint(size, size_len) {
            return None;
        }
        let data_start = pos + (id_len + size_len) as u64;
        let data_end = data_start.checked_add(size)?;
        if data_end > end {
            return None;
        }
        if id == 0x1549A966 {
            info_duration = Some(parse_ebml_info(file, data_start, data_end)?);
        } else if id == 0x1654AE6B {
            has_tracks = true;
        }
        if has_tracks && info_duration.is_some() {
            return info_duration;
        }
        if data_end <= pos {
            return None;
        }
        pos = data_end;
    }
    None
}

fn parse_webm_duration(file: &mut File, len: u64) -> Option<f64> {
    let mut pos = 0u64;
    let mut guard = 0u32;
    while pos + 2 <= len {
        guard += 1;
        if guard > 64 {
            return None;
        }
        let (id, id_len) = read_vint(file, pos, len, true, 4)?;
        let (size, size_len) = read_vint(file, pos + id_len as u64, len, false, 8)?;
        let data_start = pos + (id_len + size_len) as u64;
        let unknown = unknown_vint(size, size_len);
        let data_end = if unknown {
            len
        } else {
            data_start.checked_add(size)?
        };
        if data_end > len {
            return None;
        }
        if id == 0x18538067 {
            return parse_ebml_segment(file, data_start, data_end);
        }
        if unknown || data_end <= pos {
            return None;
        }
        pos = data_end;
    }
    None
}

fn scan_avi_hdrl(file: &mut File, mut pos: u64, end: u64) -> Option<f64> {
    let mut guard = 0u32;
    let mut duration = None;
    let mut has_stream = false;
    while pos + 8 <= end {
        guard += 1;
        if guard > 4096 {
            return None;
        }
        let mut header = [0u8; 8];
        read_at(file, pos, &mut header)?;
        let fourcc = &header[..4];
        let size = u32::from_le_bytes([header[4], header[5], header[6], header[7]]) as u64;
        let data_start = pos + 8;
        let data_end = data_start.checked_add(size)?;
        if data_end > end {
            return None;
        }
        if fourcc == b"avih" {
            if size < 40 {
                return None;
            }
            let mut data = [0u8; 40];
            read_at(file, data_start, &mut data)?;
            let micro = u32::from_le_bytes([data[0], data[1], data[2], data[3]]) as f64;
            let frames = u32::from_le_bytes([data[16], data[17], data[18], data[19]]) as f64;
            let seconds = micro * frames / 1_000_000.0;
            if !seconds.is_finite() || seconds <= 0.0 {
                return None;
            }
            duration = Some(seconds);
        } else if fourcc == b"LIST" {
            if size < 4 {
                return None;
            }
            let mut list_type = [0u8; 4];
            read_at(file, data_start, &mut list_type)?;
            if &list_type == b"strl" {
                has_stream = true;
            }
        }
        if has_stream && duration.is_some() {
            return duration;
        }
        pos = data_end.checked_add(size & 1)?;
        if pos > end {
            return None;
        }
    }
    None
}

fn parse_avi_duration(file: &mut File, len: u64) -> Option<f64> {
    let mut riff = [0u8; 12];
    read_at(file, 0, &mut riff)?;
    let first_size = u32::from_le_bytes([riff[4], riff[5], riff[6], riff[7]]) as u64;
    if first_size.checked_add(8)? < len {
        return None; // segments RIFF suivants (OpenDML) : durée partielle
    }
    let mut pos = 12u64;
    let mut guard = 0u32;
    while pos + 8 <= len {
        guard += 1;
        if guard > 4096 {
            return None;
        }
        let mut header = [0u8; 8];
        read_at(file, pos, &mut header)?;
        let fourcc = &header[..4];
        let size = u32::from_le_bytes([header[4], header[5], header[6], header[7]]) as u64;
        let data_start = pos + 8;
        let data_end = data_start.checked_add(size)?;
        if data_end > len {
            return None;
        }
        if fourcc == b"LIST" {
            if size < 4 {
                return None;
            }
            let mut list_type = [0u8; 4];
            read_at(file, data_start, &mut list_type)?;
            if &list_type == b"hdrl" {
                if let Some(seconds) = scan_avi_hdrl(file, data_start + 4, data_end) {
                    return Some(seconds);
                }
            }
        }
        pos = data_end.checked_add(size & 1)?;
        if pos > len {
            return None;
        }
    }
    None
}

fn parse_wav_duration(file: &mut File, len: u64) -> Option<f64> {
    let mut pos = 12u64;
    let mut byte_rate = None;
    let mut data_size = None;
    let mut guard = 0u32;
    while pos + 8 <= len {
        guard += 1;
        if guard > 4096 {
            return None;
        }
        let mut header = [0u8; 8];
        read_at(file, pos, &mut header)?;
        let fourcc = &header[..4];
        let size = u32::from_le_bytes([header[4], header[5], header[6], header[7]]) as u64;
        let data_start = pos + 8;
        let data_end = data_start.checked_add(size)?;
        if data_end > len {
            return None;
        }
        if fourcc == b"fmt " {
            if size < 16 {
                return None;
            }
            let mut data = [0u8; 16];
            read_at(file, data_start, &mut data)?;
            let rate = u32::from_le_bytes([data[8], data[9], data[10], data[11]]);
            if rate == 0 {
                return None;
            }
            byte_rate = Some(rate);
        } else if fourcc == b"data" {
            if size == 0 || size == u32::MAX as u64 {
                return None;
            }
            data_size = Some(size);
        }
        if byte_rate.is_some() && data_size.is_some() {
            break;
        }
        pos = data_end.checked_add(size & 1)?;
        if pos > len {
            return None;
        }
    }
    let rate = byte_rate? as f64;
    let size = data_size? as f64;
    let seconds = size / rate;
    (seconds.is_finite() && seconds > 0.0).then_some(seconds)
}

fn media_duration_path(path: &str) -> Option<f64> {
    let (mut file, len) = open_regular(path).ok()?;
    if len < 12 {
        return None;
    }
    let mut head = [0u8; 12];
    read_at(&mut file, 0, &mut head)?;
    if &head[..4] == b"RIFF" {
        if &head[8..12] == b"AVI " {
            return parse_avi_duration(&mut file, len);
        }
        if &head[8..12] == b"WAVE" {
            return parse_wav_duration(&mut file, len);
        }
        return None;
    }
    if head[..4] == [0x1A, 0x45, 0xDF, 0xA3] {
        return parse_webm_duration(&mut file, len);
    }
    if matches!(
        &head[4..8],
        b"ftyp" | b"moov" | b"mdat" | b"wide" | b"free" | b"skip"
    ) {
        return parse_mp4_duration(&mut file, len);
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_support::TempDir;

    fn png_bytes(width: u32, height: u32) -> Vec<u8> {
        let mut data = vec![137, 80, 78, 71, 13, 10, 26, 10];
        data.extend_from_slice(&13u32.to_be_bytes());
        data.extend_from_slice(b"IHDR");
        data.extend_from_slice(&width.to_be_bytes());
        data.extend_from_slice(&height.to_be_bytes());
        data.extend_from_slice(&[8, 2, 0, 0, 0]);
        data.extend_from_slice(&[0, 0, 0, 0]); // CRC IHDR (non contrôlé par la sonde)
        data.extend_from_slice(&0u32.to_be_bytes());
        data.extend_from_slice(b"IEND");
        data.extend_from_slice(&[0, 0, 0, 0]);
        data
    }

    fn bmp_bytes(width: i32, height: i32) -> Vec<u8> {
        let mut data = vec![0u8; 26];
        data[..2].copy_from_slice(b"BM");
        data[14..18].copy_from_slice(&40u32.to_le_bytes());
        data[18..22].copy_from_slice(&width.to_le_bytes());
        data[22..26].copy_from_slice(&height.to_le_bytes());
        data
    }

    fn gif_bytes(width: u16, height: u16) -> Vec<u8> {
        let mut data = Vec::new();
        data.extend_from_slice(b"GIF89a");
        data.extend_from_slice(&width.to_le_bytes());
        data.extend_from_slice(&height.to_le_bytes());
        data.extend_from_slice(&[0, 0, 0]);
        data.push(0x2C);
        data.extend_from_slice(&[0, 0, 0, 0]);
        data.extend_from_slice(&width.to_le_bytes());
        data.extend_from_slice(&height.to_le_bytes());
        data.extend_from_slice(&[0, 2, 1, 0, 0, 0x3B]);
        data
    }

    fn gif_bytes_multi_blocs(width: u16, height: u16, blocks: usize) -> Vec<u8> {
        let mut data = Vec::new();
        data.extend_from_slice(b"GIF89a");
        data.extend_from_slice(&width.to_le_bytes());
        data.extend_from_slice(&height.to_le_bytes());
        data.extend_from_slice(&[0, 0, 0]);
        data.push(0x2C);
        data.extend_from_slice(&[0, 0, 0, 0]);
        data.extend_from_slice(&width.to_le_bytes());
        data.extend_from_slice(&height.to_le_bytes());
        data.push(0);
        data.push(2); // taille minimale du code LZW
        for _ in 0..blocks {
            data.push(17);
            data.extend_from_slice(&[0x55; 17]);
        }
        data.extend_from_slice(&[0, 0x3B]); // terminateur des sous-blocs + trailer
        data
    }

    fn gif_bytes_avec_tables_de_couleurs(width: u16, height: u16) -> Vec<u8> {
        let mut data = Vec::new();
        data.extend_from_slice(b"GIF89a");
        data.extend_from_slice(&width.to_le_bytes());
        data.extend_from_slice(&height.to_le_bytes());
        data.extend_from_slice(&[0x81, 0, 0]); // table globale de 4 couleurs
        data.extend_from_slice(&[0x11; 12]);
        data.push(0x2C);
        data.extend_from_slice(&[0, 0, 0, 0]);
        data.extend_from_slice(&width.to_le_bytes());
        data.extend_from_slice(&height.to_le_bytes());
        data.push(0x80); // table locale de 2 couleurs
        data.extend_from_slice(&[0x22; 6]);
        data.push(2); // taille minimale du code LZW
        data.extend_from_slice(&[1, 0xAA, 0, 0x3B]); // sous-bloc + trailer
        data
    }

    fn jpeg_bytes(width: u16, height: u16, orientation: u16) -> Vec<u8> {
        let mut tiff = Vec::from(*b"II*\0");
        tiff.extend_from_slice(&8u32.to_le_bytes());
        tiff.extend_from_slice(&1u16.to_le_bytes());
        tiff.extend_from_slice(&0x0112u16.to_le_bytes());
        tiff.extend_from_slice(&3u16.to_le_bytes());
        tiff.extend_from_slice(&1u32.to_le_bytes());
        tiff.extend_from_slice(&orientation.to_le_bytes());
        tiff.extend_from_slice(&[0, 0]);
        tiff.extend_from_slice(&0u32.to_le_bytes());
        let mut app1 = Vec::from(*b"Exif\0\0");
        app1.extend_from_slice(&tiff);
        let mut data = Vec::new();
        data.extend_from_slice(&[0xFF, 0xD8]);
        data.extend_from_slice(&[0xFF, 0xE1]);
        data.extend_from_slice(&((app1.len() + 2) as u16).to_be_bytes());
        data.extend_from_slice(&app1);
        data.extend_from_slice(&[0xFF, 0xC0]);
        data.extend_from_slice(&11u16.to_be_bytes());
        data.push(8);
        data.extend_from_slice(&height.to_be_bytes());
        data.extend_from_slice(&width.to_be_bytes());
        data.push(1);
        data.extend_from_slice(&[1, 0x11, 0]);
        data.extend_from_slice(&[0xFF, 0xDA]);
        data
    }

    fn wav_bytes(byte_rate: u32, data_size: u32) -> Vec<u8> {
        let mut data = Vec::new();
        data.extend_from_slice(b"RIFF");
        data.extend_from_slice(&0u32.to_le_bytes());
        data.extend_from_slice(b"WAVE");
        data.extend_from_slice(b"fmt ");
        data.extend_from_slice(&16u32.to_le_bytes());
        data.extend_from_slice(&1u16.to_le_bytes());
        data.extend_from_slice(&1u16.to_le_bytes());
        data.extend_from_slice(&48_000u32.to_le_bytes());
        data.extend_from_slice(&byte_rate.to_le_bytes());
        data.extend_from_slice(&2u16.to_le_bytes());
        data.extend_from_slice(&16u16.to_le_bytes());
        data.extend_from_slice(b"data");
        data.extend_from_slice(&data_size.to_le_bytes());
        data.resize(data.len() + data_size as usize, 0);
        data
    }

    #[test]
    fn tiff_orientation_lit_les_deux_boutismes_et_refuse_les_structures_courtes() {
        let mut little = Vec::from(*b"II*\0\x08\0\0\0");
        little.extend_from_slice(&1u16.to_le_bytes());
        little.extend_from_slice(&0x0112u16.to_le_bytes());
        little.extend_from_slice(&3u16.to_le_bytes());
        little.extend_from_slice(&1u32.to_le_bytes());
        little.extend_from_slice(&6u16.to_le_bytes());
        little.extend_from_slice(&0u16.to_le_bytes());
        assert_eq!(tiff_orientation(&little), Some(Some(6)));

        let mut big = Vec::from(*b"MM\0*\0\0\0\x08");
        big.extend_from_slice(&1u16.to_be_bytes());
        big.extend_from_slice(&0x0112u16.to_be_bytes());
        big.extend_from_slice(&3u16.to_be_bytes());
        big.extend_from_slice(&1u32.to_be_bytes());
        big.extend_from_slice(&8u16.to_be_bytes());
        big.extend_from_slice(&0u16.to_be_bytes());
        assert_eq!(tiff_orientation(&big), Some(Some(8)));
        assert_eq!(tiff_orientation(b"II*\0"), None);
        assert_eq!(tiff_orientation(b"XX"), None);
    }

    #[test]
    fn image_probe_detecte_png_bmp_gif_et_refuse_un_entete_tronque() {
        let folder = TempDir::new("probe-images");
        let png = folder.write("image.png", &png_bytes(12, 7));
        assert_eq!(
            image_probe_path(png.to_str().unwrap()),
            Some((12, 7, 1, Some(false)))
        );
        let bmp = folder.write("image.bmp", &bmp_bytes(320, -200));
        assert_eq!(
            image_probe_path(bmp.to_str().unwrap()),
            Some((320, 200, 1, Some(false)))
        );
        let gif = folder.write("image.gif", &gif_bytes(16, 9));
        assert_eq!(
            image_probe_path(gif.to_str().unwrap()),
            Some((16, 9, 1, Some(false)))
        );
        let truncated = folder.write("tronque.png", &png_bytes(12, 7)[..20]);
        assert_eq!(image_probe_path(truncated.to_str().unwrap()), None);
    }

    #[test]
    fn image_probe_lit_orientation_jpeg_et_gif_a_multi_blocs() {
        let folder = TempDir::new("probe-jpeg-gif");
        let jpeg = folder.write("photo.jpg", &jpeg_bytes(640, 480, 6));
        assert_eq!(
            image_probe_path(jpeg.to_str().unwrap()),
            Some((640, 480, 6, Some(false)))
        );
        let straight = folder.write("droite.jpg", &jpeg_bytes(32, 16, 1));
        assert_eq!(
            image_probe_path(straight.to_str().unwrap()),
            Some((32, 16, 1, Some(false)))
        );
        let gif = folder.write("long.gif", &gif_bytes_multi_blocs(16, 9, 500));
        assert_eq!(
            image_probe_path(gif.to_str().unwrap()),
            Some((16, 9, 1, Some(false)))
        );
        let colors = folder.write("couleurs.gif", &gif_bytes_avec_tables_de_couleurs(20, 10));
        assert_eq!(
            image_probe_path(colors.to_str().unwrap()),
            Some((20, 10, 1, Some(false)))
        );
    }

    #[test]
    fn image_probe_refuse_un_jpeg_sans_marqueur_sos() {
        let folder = TempDir::new("probe-jpeg-sans-sos");
        let data = jpeg_bytes(32, 16, 1);
        let without_sos = folder.write("tronque.jpg", &data[..data.len() - 2]);
        assert_eq!(image_probe_path(without_sos.to_str().unwrap()), None);
        let with_sos = folder.write("complet.jpg", &data);
        assert_eq!(
            image_probe_path(with_sos.to_str().unwrap()),
            Some((32, 16, 1, Some(false)))
        );
    }

    #[test]
    fn media_duration_lit_un_wav_et_refuse_un_fichier_inconnu() {
        let folder = TempDir::new("probe-wav");
        let wav = folder.write("son.wav", &wav_bytes(10, 100));
        let duration = media_duration_path(wav.to_str().unwrap()).expect("durée WAV");
        assert!((duration - 10.0).abs() < 1e-9);
        let other = folder.write("autre.bin", b"pas un media");
        assert_eq!(media_duration_path(other.to_str().unwrap()), None);
        assert_eq!(
            media_duration_path(wav.with_file_name("absent.wav").to_str().unwrap()),
            None
        );
    }
}

/// Durée en secondes d'un média courant, lue dans son en-tête.
///
/// Formats reconnus : MP4/MOV/M4V/3GP (boîte `mvhd`), WebM/MKV (EBML `Info`),
/// AVI (`avih`) et WAV (`fmt ` + `data`). Retourne `None` pour les autres formats,
/// les fichiers fragmentés ou sans piste, les fichiers non réguliers ou les en-têtes
/// douteux : l'appelant garde alors ffprobe comme source de vérité.
#[pyfunction]
pub fn media_duration(py: Python<'_>, path: &str) -> Option<f64> {
    py.detach(|| media_duration_path(path))
}

/// Sonde la durée de plusieurs médias en parallèle hors GIL ; `None` pour chaque échec.
///
/// Avec `cancel`, le lot est traité en un appel ; une annulation renvoie `None` et
/// une exception du rappel remonte après l'arrêt des threads.
#[pyfunction]
#[pyo3(signature = (paths, workers=0, cancel=None))]
pub fn media_duration_many(
    py: Python<'_>,
    paths: Vec<String>,
    workers: usize,
    cancel: Option<&Bound<'_, PyAny>>,
) -> PyResult<Option<Vec<Option<f64>>>> {
    parallel_probe(py, paths.len(), workers, cancel, |index| {
        media_duration_path(&paths[index])
    })
}
