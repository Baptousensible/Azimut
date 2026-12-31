//! Inventaire Dedup en un seul passage : parcours, `lstat`, filtres et déduplication
//! par inode, sans créer d'objet Python par fichier.
//!
//! Le repli Python reste la référence. La fonction renvoie `None` dès qu'un nom
//! n'est pas UTF-8 ou que la plateforme n'est pas Unix : l'appelant refait alors
//! l'inventaire avec `iter_files`, sans mélange de résultats.
#![cfg_attr(not(unix), allow(dead_code))]

use std::collections::HashSet;
use std::ffi::OsStr;
use std::fs;
use std::path::Path;
#[cfg(unix)]
use std::path::PathBuf;
use std::time::UNIX_EPOCH;

use pyo3::prelude::*;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Kind {
    Dir,
    File,
    Symlink,
    Other,
    Unknown,
}

struct RawEntry {
    name: String,
    kind: Kind,
    entry: fs::DirEntry,
    dir_id: Option<(u64, u64)>,
}

struct Meta {
    kind: Kind,
    size: u64,
    mtime: f64,
    dev: u64,
    ino: u64,
}

/// Identité (périphérique, inode) d'un dossier, relevée avant de le parcourir.
type DirIdentity = (u64, u64);

/// Dossier en attente de parcours : chemin, chemin relatif et identité attendue.
type DirWork = (std::path::PathBuf, String, Option<DirIdentity>);

/// Entrée d'un lot de métadonnées : nom, type annoncé, métadonnées et identité du dossier.
type BatchEntry = (String, Kind, Option<Meta>, Option<DirIdentity>);

type InventoryTuple = (
    Vec<(usize, String, u64, f64)>,
    (u64, u64, u64, u64, u64, u64),
    Vec<(usize, String, i32)>,
    bool,
);

#[cfg(unix)]
fn dir_identity(path: &Path) -> Option<(u64, u64)> {
    use std::os::unix::fs::MetadataExt;
    let metadata = fs::symlink_metadata(path).ok()?;
    if metadata.file_type().is_symlink() || !metadata.file_type().is_dir() {
        return None;
    }
    Some((metadata.dev(), metadata.ino()))
}

#[cfg(not(unix))]
fn dir_identity(_path: &Path) -> Option<(u64, u64)> {
    None
}

/// Vrai si un nom non UTF-8 serait de toute façon écarté par les filtres de l'inventaire
/// (entrée cachée ou fichier d'extension non retenue). Un nom conservé impose encore le
/// repli Python complet, car le résultat natif ne peut pas le représenter en UTF-8.
#[cfg(unix)]
fn non_utf8_name_is_filtered(
    os_name: &OsStr,
    kind: Kind,
    skip_hidden: bool,
    wanted: &Option<HashSet<String>>,
) -> bool {
    use std::os::unix::ffi::OsStrExt;
    let bytes = os_name.as_bytes();
    if skip_hidden && bytes.first() == Some(&b'.') {
        return true;
    }
    if kind == Kind::File {
        if let Some(set) = wanted {
            let suffix = match bytes.iter().rposition(|&byte| byte == b'.') {
                Some(dot) if dot > 0 && dot + 1 < bytes.len() => &bytes[dot..],
                _ => &[][..],
            };
            let suffix = suffix.to_ascii_lowercase();
            return !set
                .iter()
                .any(|extension| extension.as_bytes() == suffix.as_slice());
        }
    }
    false
}

#[cfg(not(unix))]
fn non_utf8_name_is_filtered(
    _os_name: &OsStr,
    _kind: Kind,
    _skip_hidden: bool,
    _wanted: &Option<HashSet<String>>,
) -> bool {
    false
}

fn read_dir_names(
    path: &Path,
    expected: Option<(u64, u64)>,
    skip_hidden: bool,
    wanted: &Option<HashSet<String>>,
) -> Result<Vec<RawEntry>, i32> {
    if expected.is_some() && dir_identity(path) != expected {
        return Ok(Vec::new()); // dossier remplacé par un lien ou un autre dossier
    }
    let iterator = fs::read_dir(path).map_err(|error| error.raw_os_error().unwrap_or(0))?;
    let mut entries = Vec::new();
    for item in iterator {
        let entry = item.map_err(|error| error.raw_os_error().unwrap_or(0))?;
        let kind = match entry.file_type() {
            Ok(file_type) => {
                if file_type.is_dir() {
                    Kind::Dir
                } else if file_type.is_file() {
                    Kind::File
                } else if file_type.is_symlink() {
                    Kind::Symlink
                } else {
                    Kind::Other
                }
            }
            Err(_) => Kind::Unknown,
        };
        let name = match entry.file_name().into_string() {
            Ok(name) => name,
            Err(os_name) => {
                if non_utf8_name_is_filtered(os_name.as_os_str(), kind, skip_hidden, wanted) {
                    continue;
                }
                return Err(-1);
            }
        };
        let dir_id = if kind == Kind::Dir {
            dir_identity(&entry.path())
        } else {
            None
        };
        entries.push(RawEntry {
            name,
            kind,
            entry,
            dir_id,
        });
    }
    if expected.is_some() && dir_identity(path) != expected {
        return Ok(Vec::new());
    }
    entries.sort_by(|left, right| left.name.cmp(&right.name));
    Ok(entries)
}

fn meta_from(metadata: fs::Metadata) -> Meta {
    let file_type = metadata.file_type();
    let kind = if file_type.is_symlink() {
        Kind::Symlink
    } else if file_type.is_dir() {
        Kind::Dir
    } else if file_type.is_file() {
        Kind::File
    } else {
        Kind::Other
    };
    #[cfg(unix)]
    let (dev, ino) = {
        use std::os::unix::fs::MetadataExt;
        (metadata.dev(), metadata.ino())
    };
    #[cfg(not(unix))]
    let (dev, ino) = (0u64, 0u64);
    let mtime = match metadata.modified() {
        Ok(time) => match time.duration_since(UNIX_EPOCH) {
            Ok(duration) => duration.as_secs_f64(),
            Err(error) => -error.duration().as_secs_f64(),
        },
        Err(_) => 0.0,
    };
    Meta {
        kind,
        size: metadata.len(),
        mtime,
        dev,
        ino,
    }
}

fn file_suffix(name: &str) -> &str {
    match name.rfind('.') {
        Some(dot) if dot > 0 && dot + 1 < name.len() => &name[dot..],
        _ => "",
    }
}

fn extension_matches(name: &str, wanted: &Option<HashSet<String>>) -> bool {
    match wanted {
        None => true,
        Some(set) => set.contains(&file_suffix(name).to_lowercase()),
    }
}

/// Vrai si l'entrée sera écartée par les filtres de l'inventaire : inutile alors de lire
/// ses métadonnées. On ne l'applique pas à un `Kind::Unknown` non caché, qui peut être un
/// dossier à explorer.
fn should_skip_metadata(
    name: &str,
    kind: Kind,
    skip_hidden: bool,
    wanted: &Option<HashSet<String>>,
) -> bool {
    (skip_hidden && name.starts_with('.'))
        || (kind == Kind::File && !extension_matches(name, wanted))
}

fn is_cancelled(cancel: &Option<&Bound<'_, PyAny>>) -> PyResult<bool> {
    match cancel {
        Some(callback) => Ok(callback.call0()?.is_truthy()?),
        None => Ok(false),
    }
}

#[cfg(unix)]
fn inventory_unix(
    py: Python<'_>,
    roots: Vec<String>,
    recursive: bool,
    extensions: Option<Vec<String>>,
    skip_hidden: bool,
    min_size: u64,
    cancel: Option<&Bound<'_, PyAny>>,
) -> PyResult<Option<InventoryTuple>> {
    let wanted = extensions.map(|list| {
        list.into_iter()
            .map(|extension| extension.to_lowercase())
            .collect::<HashSet<_>>()
    });
    let mut items: Vec<(usize, String, u64, f64)> = Vec::new();
    let mut errors: Vec<(usize, String, i32)> = Vec::new();
    let mut scanned = 0u64;
    let mut empty = 0u64;
    let mut small = 0u64;
    let mut repeated = 0u64;
    let mut symlinks = 0u64;
    let mut unreadable = 0u64;
    let mut seen_inodes: HashSet<(u64, u64)> = HashSet::new();
    let mut seen_paths: HashSet<String> = HashSet::new();
    let mut was_cancelled = false;

    'roots: for (side, root_text) in roots.iter().enumerate() {
        if is_cancelled(&cancel)? {
            was_cancelled = true;
            break;
        }
        let root_path = PathBuf::from(root_text);
        let mut stack: Vec<DirWork> = vec![(root_path, String::new(), None)];
        while let Some((dir_path, rel_dir, expected)) = stack.pop() {
            if is_cancelled(&cancel)? {
                was_cancelled = true;
                break 'roots;
            }
            let entries =
                match py.detach(|| read_dir_names(&dir_path, expected, skip_hidden, &wanted)) {
                    Ok(list) => list,
                    Err(-1) => return Ok(None),
                    Err(code) => {
                        errors.push((side, rel_dir.clone(), code));
                        continue;
                    }
                };
            let mut subdirs: Vec<DirWork> = Vec::new();
            let mut cursor = 0usize;
            while cursor < entries.len() {
                if is_cancelled(&cancel)? {
                    was_cancelled = true;
                    break 'roots;
                }
                let end = (cursor + 128).min(entries.len());
                // Les métadonnées sont lues par petits lots hors du GIL : l'annulation reste
                // réactive et la mémoire ne stocke pas un statut par fichier de tout un dossier.
                let batch: Vec<BatchEntry> = py.detach(|| {
                    entries[cursor..end]
                        .iter()
                        .map(|raw| {
                            let meta = if should_skip_metadata(
                                &raw.name,
                                raw.kind,
                                skip_hidden,
                                &wanted,
                            ) {
                                None
                            } else {
                                match raw.kind {
                                    Kind::File => raw.entry.metadata().ok().map(meta_from),
                                    Kind::Unknown => {
                                        fs::symlink_metadata(raw.entry.path()).ok().map(meta_from)
                                    }
                                    Kind::Dir | Kind::Symlink | Kind::Other => None,
                                }
                            };
                            (raw.name.clone(), raw.kind, meta, raw.dir_id)
                        })
                        .collect()
                });
                for (name, announced, meta, dir_id) in batch {
                    if skip_hidden && name.starts_with('.') {
                        continue;
                    }
                    let rel = if rel_dir.is_empty() {
                        name.clone()
                    } else {
                        format!("{rel_dir}/{name}")
                    };
                    let kind = meta.as_ref().map(|value| value.kind).unwrap_or(announced);
                    match kind {
                        Kind::Dir => {
                            if recursive {
                                // Sans identité fiable (lien créé avant le stat), on n'entre pas.
                                if let Some(identity) = dir_id {
                                    subdirs.push((dir_path.join(&name), rel, Some(identity)));
                                }
                            }
                        }
                        Kind::Symlink => {
                            if extension_matches(&name, &wanted) {
                                symlinks += 1;
                            }
                        }
                        Kind::File => {
                            if !extension_matches(&name, &wanted) {
                                continue;
                            }
                            let Some(value) = meta else {
                                unreadable += 1;
                                continue;
                            };
                            if value.size == 0 {
                                empty += 1;
                                continue;
                            }
                            if min_size > 0 && value.size < min_size {
                                small += 1;
                                continue;
                            }
                            if value.ino != 0 {
                                if !seen_inodes.insert((value.dev, value.ino)) {
                                    repeated += 1;
                                    continue;
                                }
                            } else {
                                let path = dir_path.join(&name);
                                let real = fs::canonicalize(&path)
                                    .ok()
                                    .and_then(|resolved| {
                                        resolved.into_os_string().into_string().ok()
                                    })
                                    .unwrap_or_else(|| path.to_string_lossy().into_owned());
                                if !seen_paths.insert(real) {
                                    repeated += 1;
                                    continue;
                                }
                            }
                            items.push((side, rel, value.size, value.mtime));
                            scanned += 1;
                        }
                        Kind::Other => {}
                        Kind::Unknown => {
                            if meta.is_none() && announced == Kind::File {
                                unreadable += 1;
                            }
                        }
                    }
                }
                cursor = end;
                if is_cancelled(&cancel)? {
                    was_cancelled = true;
                    break 'roots;
                }
            }
            if is_cancelled(&cancel)? {
                was_cancelled = true;
                break 'roots;
            }
            for child in subdirs.into_iter().rev() {
                stack.push(child);
            }
        }
        if is_cancelled(&cancel)? {
            was_cancelled = true;
            break;
        }
    }
    Ok(Some((
        items,
        (scanned, empty, small, repeated, symlinks, unreadable),
        errors,
        was_cancelled,
    )))
}

/// Inventaire des racines Dedup : fichiers retenus, compteurs et dossiers illisibles.
///
/// Chaque élément est `(index_racine, chemin_relatif, taille, mtime)`. Les compteurs
/// suivent l'ordre `(scanned, empty, small_skipped, repeated, symlinks, unreadable)`.
/// Les erreurs sont `(index_racine, dossier_relatif, errno)`. Le dernier booléen dit
/// si l'annulation a été demandée. Retourne `None` si un nom n'est pas UTF-8 ou hors Unix.
#[pyfunction]
#[pyo3(signature = (roots, recursive, extensions, skip_hidden, min_size, cancel=None))]
pub fn dedup_inventory(
    py: Python<'_>,
    roots: Vec<String>,
    recursive: bool,
    extensions: Option<Vec<String>>,
    skip_hidden: bool,
    min_size: u64,
    cancel: Option<&Bound<'_, PyAny>>,
) -> PyResult<Option<InventoryTuple>> {
    #[cfg(unix)]
    {
        inventory_unix(
            py,
            roots,
            recursive,
            extensions,
            skip_hidden,
            min_size,
            cancel,
        )
    }
    #[cfg(not(unix))]
    {
        let _ = (
            py,
            roots,
            recursive,
            extensions,
            skip_hidden,
            min_size,
            cancel,
        );
        Ok(None)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn file_suffix_garde_le_point_initial_et_ignore_un_point_final() {
        assert_eq!(file_suffix("photo.JPG"), ".JPG");
        assert_eq!(file_suffix("archive.tar.gz"), ".gz");
        assert_eq!(file_suffix(".cache"), "");
        assert_eq!(file_suffix("fichier."), "");
        assert_eq!(file_suffix("sans_extension"), "");
    }

    #[test]
    fn extension_matches_respecte_la_casse_et_la_liste_fournie() {
        let wanted = Some(HashSet::from([".jpg".to_string(), ".png".to_string()]));
        assert!(extension_matches("Photo.JPG", &wanted));
        assert!(extension_matches("image.png", &wanted));
        assert!(!extension_matches("clip.mp4", &wanted));
        assert!(!extension_matches("sans_extension", &wanted));
        assert!(extension_matches("tout.bin", &None));
    }

    #[test]
    fn metadonnees_ignorees_pour_les_entrees_filtrees() {
        let wanted = Some(HashSet::from([".jpg".to_string()]));
        assert!(should_skip_metadata(".cache", Kind::File, true, &wanted));
        assert!(should_skip_metadata(
            "notes.txt",
            Kind::File,
            false,
            &wanted
        ));
        assert!(!should_skip_metadata(
            "photo.jpg",
            Kind::File,
            false,
            &wanted
        ));
        assert!(!should_skip_metadata(
            "inconnu",
            Kind::Unknown,
            false,
            &wanted
        ));
        assert!(should_skip_metadata(".cache", Kind::Unknown, true, &wanted));
        assert!(!should_skip_metadata("photo.jpg", Kind::File, false, &None));
    }

    #[cfg(unix)]
    #[test]
    fn nom_non_utf8_filtre_est_ignore_sans_repli() {
        use std::os::unix::ffi::OsStrExt;
        let hidden = OsStr::from_bytes(b".cache\xff.bin");
        let wrong_ext = OsStr::from_bytes(b"notes\xff.txt");
        let kept = OsStr::from_bytes(b"photo\xff.bin");
        let wanted = Some(HashSet::from([".bin".to_string()]));
        assert!(non_utf8_name_is_filtered(hidden, Kind::File, true, &wanted));
        assert!(non_utf8_name_is_filtered(
            wrong_ext,
            Kind::File,
            false,
            &wanted
        ));
        assert!(!non_utf8_name_is_filtered(kept, Kind::File, false, &wanted));
        assert!(!non_utf8_name_is_filtered(kept, Kind::File, true, &None));
    }
}
