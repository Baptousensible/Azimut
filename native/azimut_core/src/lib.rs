//! Accélérateur natif optionnel d'Azimut (extension `azimut._native`).
//!
//! Dix fonctions, utilisées seulement si l'extension est chargée ; le repli Python des
//! moteurs Dedup, Scope, Convert et Live Photos reste la référence (mêmes résultats pour les
//! formats pris en charge, et repli automatique au moindre doute) :
//! - `blake2b_file` : BLAKE2b-256 d'un fichier déjà ouvert, en blocs de 1 Mio ;
//! - `quick_digest` : empreinte rapide (échantillons début, milieu et fin) ;
//! - `similar_groups` : composantes connexes de dHash 64 bits à tolérance près,
//!   puis grappes en étoile autour du meilleur exemplaire ;
//! - `pair_visual_images` : appariement maximal des images proches (dHash + aspect) ;
//! - `digest_files` : lecture et hachage par lot de plusieurs fichiers, sur plusieurs threads ;
//! - `image_probe` : dimensions, orientation EXIF et caractère multi-images (en-têtes) ;
//! - `image_probe_many` : même sonde sur un lot de chemins, en parallèle hors GIL ;
//! - `media_duration` : durée des conteneurs MP4/MOV, WebM/MKV, AVI et WAV ;
//! - `media_duration_many` : même sonde de durée sur un lot de médias, en parallèle hors GIL ;
//! - `dedup_inventory` : parcours, `lstat`, filtres et déduplication par inode de Dedup.

mod inventory;
mod probe;

use std::collections::{HashMap, VecDeque};
use std::fs::{File, OpenOptions};
use std::io::{Read, Seek, SeekFrom};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use blake2b_simd::Params;
use pyo3::exceptions::{PyOSError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

/// Taille d'un bloc lu sur le fichier (même valeur que `CONTENT_BLOCK` de Scope et `BLOCK` de Dedup).
const BLOCK_SIZE: usize = 1024 * 1024;
// Un fichier devenu plus gros que la limite d'un lot entre l'inventaire et l'ouverture est
// signalé à Python, qui le reprend fichier par fichier avec le wrapper annulable.
const RETRY_MARKER: &str = "__azimut_lot_trop_gros__";
/// Tolérance maximale des moteurs Python (`MAX_TOLERANCE`) : au-delà, le découpage en tranches
/// de 64 bits ne garantit plus qu'une paire proche partage une tranche.
const MAX_TOLERANCE: u32 = 7;
/// Au-delà, l'arbre BK remplace la comparaison deux à deux (`BKTREE_THRESHOLD`).
const BK_TREE_THRESHOLD: usize = 256;
/// Plafond du nombre total d'arêtes d'appariement visuel (mémoire bornée).
const MAX_VISUAL_EDGES: usize = 5_000_000;
/// Version de l'API native ; le pont Python refuse une extension d'une autre version.
const API_VERSION: u32 = 2;
/// Intervalle minimal entre deux appels au rappel d'annulation Python.
const CANCEL_CHECK_INTERVAL: Duration = Duration::from_millis(20);

/// État partagé d'annulation entre threads Rust et rappel Python.
///
/// Le rappel Python n'est appelé qu'après le délai minimal `CANCEL_CHECK_INTERVAL` ;
/// le premier contrôle est immédiat. Une exception du rappel est mémorisée et remonte
/// à l'appelant après l'arrêt des threads.
pub(crate) struct CancelShared {
    callback: Option<Py<PyAny>>,
    last: Mutex<Option<Instant>>,
    cancelled: AtomicBool,
    error: Mutex<Option<PyErr>>,
}

impl CancelShared {
    pub(crate) fn new(cancel: Option<&Bound<'_, PyAny>>) -> Self {
        Self {
            callback: cancel.map(|callback| callback.clone().unbind()),
            last: Mutex::new(None),
            cancelled: AtomicBool::new(false),
            error: Mutex::new(None),
        }
    }

    pub(crate) fn is_cancelled(&self) -> bool {
        self.cancelled.load(Ordering::Relaxed)
    }

    fn record_error(&self, error: PyErr) {
        if let Ok(mut slot) = self.error.lock() {
            if slot.is_none() {
                *slot = Some(error);
            }
        }
        self.cancelled.store(true, Ordering::Relaxed);
    }

    /// Vrai si l'annulation est demandée ou si le rappel a levé une exception.
    ///
    /// Le rappel est limité à un appel par `CANCEL_CHECK_INTERVAL` ; sans rappel,
    /// la fonction revient tout de suite.
    pub(crate) fn check(&self) -> bool {
        if self.is_cancelled() {
            return true;
        }
        let Some(callback) = &self.callback else {
            return false;
        };
        let now = Instant::now();
        let mut last = match self.last.try_lock() {
            Ok(guard) => guard,
            Err(_) => return false,
        };
        if let Some(previous) = *last {
            if now.duration_since(previous) < CANCEL_CHECK_INTERVAL {
                return false;
            }
        }
        *last = Some(now);
        drop(last);
        let outcome = Python::attach(|py| -> PyResult<bool> {
            Ok(callback.bind(py).call0()?.is_truthy()?)
        });
        match outcome {
            Ok(true) => {
                self.cancelled.store(true, Ordering::Relaxed);
                true
            }
            Ok(false) => false,
            Err(error) => {
                self.record_error(error);
                true
            }
        }
    }

    pub(crate) fn take_error(&self) -> Option<PyErr> {
        self.error.lock().ok().and_then(|mut slot| slot.take())
    }
}

/// Limiteur des points de contrôle Python dans `similar_groups`.
struct CheckThrottle {
    last: Instant,
}

impl CheckThrottle {
    fn new() -> Self {
        Self {
            last: Instant::now()
                .checked_sub(CANCEL_CHECK_INTERVAL)
                .unwrap_or_else(Instant::now),
        }
    }

    fn tick(&mut self, cancel: &Option<Py<PyAny>>) -> PyResult<()> {
        if cancel.is_none() {
            return Ok(());
        }
        if self.last.elapsed() >= CANCEL_CHECK_INTERVAL {
            checkpoint(cancel)?;
            self.last = Instant::now();
        }
        Ok(())
    }
}

/// Nombre de threads effectifs pour un lot de `count` éléments.
///
/// `workers == 0` demande le nombre de cœurs. Une demande explicite est plafonnée à
/// 4 × cœurs pour qu'une valeur aberrante de l'appelant ne tente pas de créer des
/// milliers de threads.
fn bounded_threads(workers: usize, count: usize, available: usize) -> usize {
    if count == 0 {
        return 0;
    }
    let available = available.max(1);
    let wanted = if workers == 0 {
        available
    } else {
        workers.min(available.saturating_mul(4))
    };
    wanted.max(1).min(count)
}

/// Valide un classement d'indices (une permutation de `0..n`) ou renvoie l'ordre naturel.
fn validate_order(order: Option<Vec<usize>>, n: usize, name: &str) -> PyResult<Vec<usize>> {
    let list = match order {
        Some(list) => list,
        None => return Ok((0..n).collect()),
    };
    if list.len() != n {
        return Err(PyValueError::new_err(format!(
            "{name} doit contenir chaque indice une seule fois"
        )));
    }
    let mut seen = vec![false; n];
    for &idx in &list {
        if idx >= n || seen[idx] {
            return Err(PyValueError::new_err(format!(
                "{name} doit contenir chaque indice une seule fois"
            )));
        }
        seen[idx] = true;
    }
    Ok(list)
}

/// Met à jour un état BLAKE2b avec un bloc lu sur `handle`, Hors GIL.
fn update_from_read(
    state: &mut blake2b_simd::State,
    py: Python<'_>,
    handle: &Bound<'_, PyAny>,
    amount: u64,
    exact: bool,
) -> PyResult<()> {
    let data = handle.call_method1("read", (amount,))?;
    let bytes = data.cast::<PyBytes>()?;
    let slice = bytes.as_bytes();
    if exact && slice.len() as u64 != amount {
        return Err(PyOSError::new_err(format!(
            "lecture incomplète : {amount} octet(s) attendu(s), {} lu(s)",
            slice.len()
        )));
    }
    py.detach(|| {
        state.update(slice);
    });
    Ok(())
}

/// Lit tout le flux en exigeant exactement `expected` octets.
///
/// La lecture demande `expected + 1` octets : un octet supplémentaire disponible pendant
/// la lecture est ainsi vu et refusé, même si la taille du flux redevient `expected`
/// avant le contrôle final.
fn update_complete_read(
    state: &mut blake2b_simd::State,
    py: Python<'_>,
    handle: &Bound<'_, PyAny>,
    expected: u64,
) -> PyResult<()> {
    let data = handle.call_method1("read", (expected.saturating_add(1),))?;
    let bytes = data.cast::<PyBytes>()?;
    let slice = bytes.as_bytes();
    if slice.len() as u64 != expected {
        return Err(PyOSError::new_err(format!(
            "taille du fichier modifiée pendant la lecture (attendue {expected}, {} lus)",
            slice.len()
        )));
    }
    py.detach(|| {
        state.update(slice);
    });
    Ok(())
}

/// Taille réelle d'un flux Python positionnable, sans changer sa position courante.
fn stream_len(handle: &Bound<'_, PyAny>) -> PyResult<u64> {
    let current = handle.call_method0("tell")?.extract::<u64>()?;
    handle.call_method1("seek", (0, 2))?;
    let end = handle.call_method0("tell")?.extract::<u64>()?;
    handle.call_method1("seek", (current, 0))?;
    Ok(end)
}

fn check_stream_size(handle: &Bound<'_, PyAny>, expected: u64) -> PyResult<()> {
    let actual = stream_len(handle)?;
    if actual != expected {
        return Err(PyOSError::new_err(format!(
            "taille du fichier modifiée pendant la lecture (attendue {expected}, réelle {actual})"
        )));
    }
    Ok(())
}

/// Empreinte BLAKE2b-256 (hexadécimal) du contenu restant de `handle`, lu par blocs de 1 Mio.
///
/// `handle` est un fichier binaire déjà ouvert et contrôlé par l'appelant. Renvoie `None` si
/// `cancel()` devient vrai entre deux blocs. Le hachage lui-même libère le GIL : plusieurs
/// threads (audit Scope) hachent en parallèle.
#[pyfunction]
#[pyo3(signature = (handle, cancel=None))]
fn blake2b_file(
    py: Python<'_>,
    handle: &Bound<'_, PyAny>,
    cancel: Option<&Bound<'_, PyAny>>,
) -> PyResult<Option<String>> {
    let mut state = Params::new().hash_length(32).to_state();
    loop {
        if let Some(callback) = cancel {
            if callback.call0()?.is_truthy()? {
                return Ok(None);
            }
        }
        let block = handle.call_method1("read", (BLOCK_SIZE,))?;
        let bytes = block.cast::<PyBytes>()?;
        let slice = bytes.as_bytes();
        if slice.is_empty() {
            break;
        }
        py.detach(|| {
            state.update(slice);
        });
    }
    Ok(Some(state.finalize().to_hex().to_string()))
}

/// Empreinte rapide de Dedup : (hex, True) si `size <= limit` (fichier entier haché, 32 octets),
/// sinon (hex, False) pour le préfixe de longueur (`size` en petit-boutiste) et les trois
/// échantillons de `sample` octets (début, milieu, fin), avec un condensat de 16 octets.
///
/// Même lecture et même résultat que le repli Python de `azimut.modules.dedup.engine`.
#[pyfunction]
fn quick_digest(
    py: Python<'_>,
    handle: &Bound<'_, PyAny>,
    size: u64,
    limit: u64,
    sample: u64,
) -> PyResult<(String, bool)> {
    check_stream_size(handle, size)?;
    if size <= limit {
        let mut state = Params::new().hash_length(32).to_state();
        update_complete_read(&mut state, py, handle, size)?;
        check_stream_size(handle, size)?;
        return Ok((state.finalize().to_hex().to_string(), true));
    }
    let mut state = Params::new().hash_length(16).to_state();
    state.update(&size.to_le_bytes());
    update_from_read(&mut state, py, handle, sample, false)?;
    let middle = (size / 2).saturating_sub(sample / 2);
    handle.call_method1("seek", (middle,))?;
    update_from_read(&mut state, py, handle, sample, false)?;
    let end = size.saturating_sub(sample);
    handle.call_method1("seek", (end,))?;
    update_from_read(&mut state, py, handle, sample, false)?;
    check_stream_size(handle, size)?;
    Ok((state.finalize().to_hex().to_string(), false))
}

/// Appelle le rappel d'annulation (`hooks.check` ou `cancel`) en reprenant brièvement le GIL.
fn checkpoint(cancel: &Option<Py<PyAny>>) -> PyResult<()> {
    if let Some(callback) = cancel {
        Python::attach(|py| -> PyResult<()> {
            callback.call0(py)?;
            Ok(())
        })?;
    }
    Ok(())
}

/// Nœud d'un arbre BK sur la distance de Hamming de 64 bits.
struct BkNode {
    key: u64,
    values: Vec<usize>,
    children: Vec<usize>,
}

/// Arbre BK (mêmes règles que `_BKTree` du repli Python).
struct BkTree {
    nodes: Vec<BkNode>,
}

impl BkTree {
    fn new() -> Self {
        Self { nodes: Vec::new() }
    }

    fn add(&mut self, key: u64, value: usize) {
        if self.nodes.is_empty() {
            self.nodes.push(BkNode {
                key,
                values: vec![value],
                children: Vec::new(),
            });
            return;
        }
        let mut current = 0usize;
        loop {
            let distance = (key ^ self.nodes[current].key).count_ones();
            if distance == 0 {
                self.nodes[current].values.push(value);
                return;
            }
            let mut next = None;
            for &child in &self.nodes[current].children {
                // L'arête porte la distance entre le nœud courant et son enfant, pas entre la clé
                // insérée et l'enfant (c'était l'erreur de l'ancien _BKTree Python).
                if (self.nodes[current].key ^ self.nodes[child].key).count_ones() == distance {
                    next = Some(child);
                    break;
                }
            }
            if let Some(child) = next {
                current = child;
            } else {
                let index = self.nodes.len();
                self.nodes.push(BkNode {
                    key,
                    values: vec![value],
                    children: Vec::new(),
                });
                self.nodes[current].children.push(index);
                return;
            }
        }
    }

    fn query(&self, key: u64, max_distance: u32) -> Vec<usize> {
        let mut found = Vec::new();
        if self.nodes.is_empty() {
            return found;
        }
        let mut stack = vec![0usize];
        while let Some(index) = stack.pop() {
            let node = &self.nodes[index];
            let distance = (key ^ node.key).count_ones();
            if distance <= max_distance {
                found.extend(node.values.iter().copied());
            }
            let low = distance.saturating_sub(max_distance);
            let high = distance + max_distance;
            for &child in &node.children {
                let edge = (node.key ^ self.nodes[child].key).count_ones();
                if low <= edge && edge <= high {
                    stack.push(child);
                }
            }
        }
        found
    }
}

fn find(parent: &mut [usize], mut x: usize) -> usize {
    while parent[x] != x {
        parent[x] = parent[parent[x]];
        x = parent[x];
    }
    x
}

fn union(parent: &mut [usize], a: usize, b: usize) {
    let ra = find(parent, a);
    let rb = find(parent, b);
    if ra != rb {
        parent[rb] = ra;
    }
}

/// Tranches de 64 bits utilisées pour indexer les paires proches : si deux empreintes sont à
/// distance <= tolérance, elles partagent forcément l'une des `tolérance + 1` tranches.
fn chunk_layout(tolerance: u32) -> Vec<(u32, u64)> {
    if tolerance == 0 {
        return Vec::new();
    }
    let parts = ((tolerance + 1).min(8)) as usize;
    let (width, extra) = (64 / parts, 64 % parts);
    let mut shifts = Vec::with_capacity(parts);
    let mut offset = 0u32;
    for index in 0..parts {
        let bits = width + if index < extra { 1 } else { 0 };
        let mask = (1u64 << bits) - 1;
        shifts.push((offset, mask));
        offset += bits as u32;
    }
    shifts
}

/// Regroupe des empreintes dHash 64 bits.
///
/// Retourne `(grappes, isolés, plus_grand_paquet)` :
/// - `grappes` : listes d'indices (croissants) des grappes de deux unités ou plus, dans l'ordre
///   des composantes puis des ancres ;
/// - `isolés` : indices des ancres restées seules, dans le même ordre ;
/// - `plus_grand_paquet` : taille du plus grand paquet de tranches (pour le journal Dedup).
///
/// `order` donne les indices du meilleur exemplaire au moins bon (pixels, taille, chemin pour
/// Dedup) : l'ancre d'une grappe est le premier membre encore libre de ce classement.
/// `check` est un point de contrôle (comme ``hooks.check`` de Dedup) appelé périodiquement ;
/// son exception éventuelle remonte tel quel et interrompt le calcul.
#[pyfunction]
#[pyo3(signature = (hashes, tolerance, order=None, check=None))]
fn similar_groups(
    py: Python<'_>,
    hashes: Vec<u64>,
    tolerance: u32,
    order: Option<Vec<usize>>,
    check: Option<&Bound<'_, PyAny>>,
) -> PyResult<(Vec<Vec<usize>>, Vec<usize>, usize)> {
    if tolerance > MAX_TOLERANCE {
        return Err(PyValueError::new_err(format!(
            "tolérance hors bornes (0 à {MAX_TOLERANCE}) : {tolerance}"
        )));
    }
    let n = hashes.len();
    let order = validate_order(order, n, "order")?;
    let check_obj: Option<Py<PyAny>> = check.map(|callback| callback.clone().unbind());
    checkpoint(&check_obj)?;
    if n == 0 {
        return Ok((Vec::new(), Vec::new(), 0));
    }
    py.detach(move || -> PyResult<(Vec<Vec<usize>>, Vec<usize>, usize)> {
        let mut throttle = CheckThrottle::new();
        // Rang de chaque indice dans le classement des ancres (0 = meilleur).
        let mut priority = vec![0usize; n];
        for (rank, &idx) in order.iter().enumerate() {
            priority[idx] = rank;
        }

        // Un seul représentant par empreinte identique (le premier indice rencontré).
        let mut rep_of: Vec<usize> = vec![0; n];
        let mut rep_position: HashMap<u64, usize> = HashMap::new();
        let mut rep_hashes: Vec<u64> = Vec::new();
        for (idx, &hash) in hashes.iter().enumerate() {
            let position = match rep_position.get(&hash) {
                Some(&position) => position,
                None => {
                    let position = rep_hashes.len();
                    rep_position.insert(hash, position);
                    rep_hashes.push(hash);
                    position
                }
            };
            rep_of[idx] = position;
        }
        let m = rep_hashes.len();
        let mut parent: Vec<usize> = (0..m).collect();
        let chunks = chunk_layout(tolerance);
        let mut largest_bucket = 0usize;

        if !chunks.is_empty() {
            // Tableau plat (m × parties) : une allocation au lieu d'une Vec par empreinte.
            let parts = chunks.len();
            let mut chunk_values = Vec::with_capacity(m * parts);
            for &hash in &rep_hashes {
                for &(shift, mask) in &chunks {
                    chunk_values.push((hash >> shift) & mask);
                }
            }
            let mut buckets: HashMap<(usize, u64), Vec<usize>> = HashMap::new();
            for position in 0..m {
                let base = position * parts;
                for chunk in 0..parts {
                    buckets
                        .entry((chunk, chunk_values[base + chunk]))
                        .or_default()
                        .push(position);
                }
            }
            let mut keys: Vec<(usize, u64)> = buckets.keys().copied().collect();
            keys.sort_unstable();
            for key in keys {
                let members = &buckets[&key];
                if members.len() > largest_bucket {
                    largest_bucket = members.len();
                }
                if members.len() < 2 {
                    continue;
                }
                throttle.tick(&check_obj)?;
                let chunk = key.0;
                if members.len() > BK_TREE_THRESHOLD {
                    // Gros paquet : l'arbre BK ne visite que les empreintes à distance <= tolérance.
                    let mut tree = BkTree::new();
                    for (pos, &position) in members.iter().enumerate() {
                        if pos.is_multiple_of(128) {
                            throttle.tick(&check_obj)?;
                        }
                        let hash = rep_hashes[position];
                        for other in tree.query(hash, tolerance) {
                            union(&mut parent, position, other);
                        }
                        tree.add(hash, position);
                    }
                } else {
                    for a in 0..members.len() - 1 {
                        let ia = members[a];
                        let ha = rep_hashes[ia];
                        let base_a = ia * parts;
                        if a.is_multiple_of(128) {
                            throttle.tick(&check_obj)?;
                        }
                        for &ib in &members[a + 1..] {
                            if (ha ^ rep_hashes[ib]).count_ones() > tolerance {
                                continue;
                            }
                            if chunk > 0 {
                                let base_b = ib * parts;
                                if (0..chunk).any(|earlier| {
                                    chunk_values[base_a + earlier] == chunk_values[base_b + earlier]
                                }) {
                                    continue;
                                }
                            }
                            union(&mut parent, ia, ib);
                        }
                    }
                }
            }
        }

        // Composantes : chaque représentant rejoint sa racine, puis les indices d'origine sont
        // regroupés dans l'ordre croissant (même ordre que le dictionnaire `comps` du repli Python).
        let mut rep_to_component = vec![usize::MAX; m];
        let mut component_of = vec![usize::MAX; m];
        let mut components: Vec<Vec<usize>> = Vec::new();
        for (position, slot) in component_of.iter_mut().enumerate() {
            let root = find(&mut parent, position);
            let component = if rep_to_component[root] == usize::MAX {
                let id = components.len();
                rep_to_component[root] = id;
                components.push(Vec::new());
                id
            } else {
                rep_to_component[root]
            };
            *slot = component;
        }
        for (idx, &position) in rep_of.iter().enumerate() {
            let component = component_of[position];
            components[component].push(idx);
        }

        // Grappes en étoile : chaque ancre libre prend les membres libres à sa distance <= tolérance.
        let mut clusters: Vec<Vec<usize>> = Vec::new();
        let mut singles: Vec<usize> = Vec::new();
        for component in &components {
            let size = component.len();
            let mut pending = vec![true; size];
            let mut local_order: Vec<usize> = (0..size).collect();
            local_order.sort_by_key(|&local| priority[component[local]]);
            let tree = if size > BK_TREE_THRESHOLD {
                let mut built = BkTree::new();
                for (local, &global) in component.iter().enumerate() {
                    built.add(hashes[global], local);
                }
                Some(built)
            } else {
                None
            };
            for &anchor in &local_order {
                if !pending[anchor] {
                    continue;
                }
                throttle.tick(&check_obj)?;
                let anchor_hash = hashes[component[anchor]];
                let mut cluster: Vec<usize> = Vec::new();
                match &tree {
                    Some(tree) => {
                        for local in tree.query(anchor_hash, tolerance) {
                            if pending[local] {
                                cluster.push(local);
                            }
                        }
                    }
                    None => {
                        for local in 0..size {
                            if pending[local]
                                && (hashes[component[local]] ^ anchor_hash).count_ones()
                                    <= tolerance
                            {
                                cluster.push(local);
                            }
                        }
                    }
                }
                if cluster.len() >= 2 {
                    let mut globals: Vec<usize> =
                        cluster.iter().map(|&local| component[local]).collect();
                    globals.sort_unstable();
                    clusters.push(globals);
                } else if let Some(&local) = cluster.first() {
                    singles.push(component[local]);
                }
                for local in cluster {
                    pending[local] = false;
                }
            }
        }
        Ok((clusters, singles, largest_bucket))
    })
}

/// Vrai si deux signatures peuvent être rapprochées (mêmes règles que `visual_similar`).
#[allow(clippy::too_many_arguments)] // mêmes paramètres que le repli Python
fn visual_similar(
    dhash_a: u64,
    aspect_a: f64,
    pixels_a: f64,
    dhash_b: u64,
    aspect_b: f64,
    pixels_b: f64,
    tolerance: u32,
    aspect_tolerance: f64,
    pixel_tolerance: f64,
) -> bool {
    if dhash_a == 0 || dhash_a == u64::MAX || dhash_b == 0 || dhash_b == u64::MAX {
        return false;
    }
    let allowed = aspect_tolerance * aspect_a.max(aspect_b);
    if (aspect_a - aspect_b).abs() > allowed {
        return false;
    }
    let pixel_limit = pixel_tolerance * pixels_a.max(pixels_b);
    if (pixels_a - pixels_b).abs() > pixel_limit {
        return false;
    }
    (dhash_a ^ dhash_b).count_ones() <= tolerance
}

/// Index des dHash de B pour l'appariement visuel.
///
/// Pour une tolérance <= 3 et un lot assez grand, quatre tranches de 16 bits suffisent
/// (pigeonhole) au lieu de huit tranches de 8 bits. Les seaux sont stockés dans des
/// tableaux contigus (offsets et indices) pour éviter des dizaines de milliers de `Vec`.
struct VisualBucketIndex {
    chunks: Vec<(u32, u32)>,
    bucket_count: usize,
    offsets: Vec<usize>,
    indices: Vec<usize>,
}

impl VisualBucketIndex {
    fn new(tolerance: u32, count: usize) -> Self {
        let chunks = if tolerance <= 3 && count >= 256 {
            vec![(0, 0xFFFF), (16, 0xFFFF), (32, 0xFFFF), (48, 0xFFFF)]
        } else {
            (0..8u32).map(|chunk| (chunk * 8, 0xFF)).collect()
        };
        let bucket_count = if chunks.len() == 4 { 65_536 } else { 256 };
        Self {
            chunks,
            bucket_count,
            offsets: Vec::new(),
            indices: Vec::new(),
        }
    }

    fn build(&mut self, order: &[usize], hashes: &[u64], valid: &[bool]) {
        let total = self.chunks.len() * self.bucket_count;
        let mut counts = vec![0usize; total];
        for &idx in order {
            if !valid[idx] {
                continue;
            }
            let hash = hashes[idx];
            for (chunk_index, &(shift, mask)) in self.chunks.iter().enumerate() {
                let value = ((hash >> shift) & mask as u64) as usize;
                counts[chunk_index * self.bucket_count + value] += 1;
            }
        }
        let mut offsets = Vec::with_capacity(total + 1);
        offsets.push(0);
        for count in &counts {
            let next = offsets[offsets.len() - 1] + count;
            offsets.push(next);
        }
        let mut next = offsets[..total].to_vec();
        let mut indices = vec![0usize; offsets[total]];
        for &idx in order {
            if !valid[idx] {
                continue;
            }
            let hash = hashes[idx];
            for (chunk_index, &(shift, mask)) in self.chunks.iter().enumerate() {
                let value = ((hash >> shift) & mask as u64) as usize;
                let slot = chunk_index * self.bucket_count + value;
                let position = next[slot];
                indices[position] = idx;
                next[slot] = position + 1;
            }
        }
        self.offsets = offsets;
        self.indices = indices;
    }

    fn bucket(&self, chunk_index: usize, hash: u64) -> &[usize] {
        let (shift, mask) = self.chunks[chunk_index];
        let value = ((hash >> shift) & mask as u64) as usize;
        let slot = chunk_index * self.bucket_count + value;
        &self.indices[self.offsets[slot]..self.offsets[slot + 1]]
    }
}

/// Appariement biparti maximal des images visuellement proches.
///
/// Reproduit exactement `_maximum_visual_pairs` du repli Python : mêmes candidats par octet de
/// dHash, même tri des arêtes (distance, écart d'aspect, ordre naturel du nom), même recherche de
/// chemins augmentants (BFS itératif). `order_a` et `order_b` classent les indices selon l'ordre
/// naturel de leurs noms ; pour B, les noms égaux sont départagés par leur chaîne (ordre total).
/// Retourne des couples d'indices `(indice_a, indice_b)` dans l'ordre d'insertion de `pair_a`.
#[pyfunction]
#[pyo3(signature = (dhashes_a, widths_a, heights_a, dhashes_b, widths_b, heights_b,
                    order_a=None, order_b=None, tolerance=3, aspect_tolerance=0.01,
                    check=None, pixel_tolerance=0.02))]
#[allow(clippy::too_many_arguments)]
fn pair_visual_images(
    py: Python<'_>,
    dhashes_a: Vec<u64>,
    widths_a: Vec<u64>,
    heights_a: Vec<u64>,
    dhashes_b: Vec<u64>,
    widths_b: Vec<u64>,
    heights_b: Vec<u64>,
    order_a: Option<Vec<usize>>,
    order_b: Option<Vec<usize>>,
    tolerance: u32,
    aspect_tolerance: f64,
    check: Option<&Bound<'_, PyAny>>,
    pixel_tolerance: f64,
) -> PyResult<Vec<(usize, usize)>> {
    let n_a = dhashes_a.len();
    let n_b = dhashes_b.len();
    if widths_a.len() != n_a || heights_a.len() != n_a {
        return Err(PyValueError::new_err(
            "widths_a et heights_a doivent avoir la même longueur que dhashes_a",
        ));
    }
    if widths_b.len() != n_b || heights_b.len() != n_b {
        return Err(PyValueError::new_err(
            "widths_b et heights_b doivent avoir la même longueur que dhashes_b",
        ));
    }
    if tolerance > 64 {
        return Err(PyValueError::new_err(format!(
            "tolérance hors bornes (0 à 64) : {tolerance}"
        )));
    }
    if !aspect_tolerance.is_finite() || aspect_tolerance < 0.0 {
        return Err(PyValueError::new_err(
            "aspect_tolerance doit être fini et positif ou nul",
        ));
    }
    if !pixel_tolerance.is_finite() || pixel_tolerance < 0.0 {
        return Err(PyValueError::new_err(
            "pixel_tolerance doit être fini et positif ou nul",
        ));
    }
    let order_a = validate_order(order_a, n_a, "order_a")?;
    let order_b = validate_order(order_b, n_b, "order_b")?;
    let check_obj: Option<Py<PyAny>> = check.map(|callback| callback.clone().unbind());
    checkpoint(&check_obj)?;
    if n_a == 0 || n_b == 0 {
        return Ok(Vec::new());
    }
    py.detach(move || -> PyResult<Vec<(usize, usize)>> {
        let aspects_a: Vec<f64> = (0..n_a)
            .map(|i| {
                if heights_a[i] == 0 {
                    0.0
                } else {
                    widths_a[i] as f64 / heights_a[i] as f64
                }
            })
            .collect();
        let aspects_b: Vec<f64> = (0..n_b)
            .map(|i| {
                if heights_b[i] == 0 {
                    0.0
                } else {
                    widths_b[i] as f64 / heights_b[i] as f64
                }
            })
            .collect();
        let valid_a: Vec<bool> = (0..n_a)
            .map(|i| heights_a[i] != 0 && dhashes_a[i] != 0 && dhashes_a[i] != u64::MAX)
            .collect();
        let valid_b: Vec<bool> = (0..n_b)
            .map(|i| heights_b[i] != 0 && dhashes_b[i] != 0 && dhashes_b[i] != u64::MAX)
            .collect();
        let mut rank_b = vec![0usize; n_b];
        for (rank, &idx) in order_b.iter().enumerate() {
            rank_b[idx] = rank;
        }

        // Index des B par tranches de dHash, dans l'ordre de `order_b` (départage déterministe).
        let valid_b_count = valid_b.iter().filter(|&&value| value).count();
        let mut visual_index = VisualBucketIndex::new(tolerance, valid_b_count);
        visual_index.build(&order_b, &dhashes_b, &valid_b);

        let mut adjacency: Vec<Vec<usize>> = vec![Vec::new(); n_a];
        let mut seen_b = vec![usize::MAX; n_b];
        let mut step = 0usize;
        let mut total_edges = 0usize;
        for &idx_a in &order_a {
            if !valid_a[idx_a] {
                continue;
            }
            if step.is_multiple_of(128) {
                checkpoint(&check_obj)?;
            }
            step += 1;
            let hash_a = dhashes_a[idx_a];
            let mut edges: Vec<(u32, f64, usize, usize)> = Vec::new();
            let mark = idx_a;
            for chunk in 0..visual_index.chunks.len() {
                for &idx_b in visual_index.bucket(chunk, hash_a) {
                    if seen_b[idx_b] == mark {
                        continue;
                    }
                    seen_b[idx_b] = mark;
                    if !valid_b[idx_b] {
                        continue;
                    }
                    let pixels_a = widths_a[idx_a] as f64 * heights_a[idx_a] as f64;
                    let pixels_b = widths_b[idx_b] as f64 * heights_b[idx_b] as f64;
                    if !visual_similar(
                        hash_a,
                        aspects_a[idx_a],
                        pixels_a,
                        dhashes_b[idx_b],
                        aspects_b[idx_b],
                        pixels_b,
                        tolerance,
                        aspect_tolerance,
                        pixel_tolerance,
                    ) {
                        continue;
                    }
                    let distance = (hash_a ^ dhashes_b[idx_b]).count_ones();
                    let aspect_diff = (aspects_a[idx_a] - aspects_b[idx_b]).abs();
                    if edges.len() >= MAX_VISUAL_EDGES.saturating_sub(total_edges) {
                        return Err(PyValueError::new_err(format!(
                            "trop de paires visuelles candidates (plafond {MAX_VISUAL_EDGES})"
                        )));
                    }
                    edges.push((distance, aspect_diff, rank_b[idx_b], idx_b));
                }
            }
            if edges.is_empty() {
                continue;
            }
            edges.sort_by(|left, right| {
                left.0
                    .cmp(&right.0)
                    .then_with(|| left.1.total_cmp(&right.1))
                    .then_with(|| left.2.cmp(&right.2))
            });
            total_edges += edges.len();
            adjacency[idx_a] = edges.iter().map(|edge| edge.3).collect();
        }

        // Recherche de chemins augmentants : algorithme identique à `_maximum_visual_pairs`.
        let mut pair_a: Vec<Option<usize>> = vec![None; n_a];
        let mut pair_b: Vec<Option<usize>> = vec![None; n_b];
        let mut insertion: Vec<usize> = Vec::new();
        // Tableaux réutilisés d'une recherche de chemin à l'autre : un numéro de génération
        // remplace la remise à zéro complète en O(n_a + n_b).
        let mut parent_b: Vec<usize> = vec![usize::MAX; n_b];
        let mut visited_b: Vec<usize> = vec![0; n_b];
        let mut dead_b: Vec<bool> = vec![false; n_b];
        let mut touched_b: Vec<usize> = Vec::new();
        let mut queued_a: Vec<usize> = vec![0; n_a];
        let mut queue: VecDeque<usize> = VecDeque::new();
        let mut generation = 0usize;
        let mut launched = 0usize;
        let mut search_edges = 0usize;
        loop {
            checkpoint(&check_obj)?;
            let mut progress = false;
            for &start in &order_a {
                if pair_a[start].is_some() || adjacency[start].is_empty() {
                    continue;
                }
                launched += 1;
                if launched.is_multiple_of(128) {
                    checkpoint(&check_obj)?;
                }
                generation += 1;
                let mark = generation;
                queue.clear();
                touched_b.clear();
                queue.push_back(start);
                queued_a[start] = mark;
                let mut target: Option<usize> = None;
                while let Some(name_a) = queue.pop_front() {
                    for &name_b in &adjacency[name_a] {
                        search_edges += 1;
                        if search_edges.is_multiple_of(4096) {
                            checkpoint(&check_obj)?;
                        }
                        if dead_b[name_b] || visited_b[name_b] == mark {
                            continue;
                        }
                        visited_b[name_b] = mark;
                        touched_b.push(name_b);
                        parent_b[name_b] = name_a;
                        match pair_b[name_b] {
                            None => {
                                target = Some(name_b);
                                break;
                            }
                            Some(other_a) => {
                                if queued_a[other_a] != mark {
                                    queued_a[other_a] = mark;
                                    queue.push_back(other_a);
                                }
                            }
                        }
                    }
                    if target.is_some() {
                        break;
                    }
                }
                let mut name_b = match target {
                    Some(value) => value,
                    None => {
                        for &visited in &touched_b {
                            dead_b[visited] = true;
                        }
                        continue;
                    }
                };
                loop {
                    let name_a = parent_b[name_b];
                    let previous = pair_a[name_a];
                    if previous.is_none() {
                        insertion.push(name_a);
                    }
                    pair_a[name_a] = Some(name_b);
                    pair_b[name_b] = Some(name_a);
                    match previous {
                        Some(value) => name_b = value,
                        None => break,
                    }
                }
                progress = true;
            }
            if !progress {
                break;
            }
        }
        Ok(insertion
            .into_iter()
            .filter_map(|idx_a| pair_a[idx_a].map(|idx_b| (idx_a, idx_b)))
            .collect())
    })
}

/// État d'un hachage unitaire dans `digest_files`.
#[derive(Debug)]
struct FileOutcome {
    digest: Option<String>,
    full: bool,
    error_code: u32,
    error_message: Option<String>,
}

impl FileOutcome {
    fn error(code: u32, message: Option<String>) -> Self {
        Self {
            digest: None,
            full: false,
            error_code: code,
            error_message: message,
        }
    }
}

#[derive(Clone, Copy)]
enum DigestKind {
    Full,
    Quick,
}

/// Traduit un code Win32 de `GetLastError` vers l'errno du CRT Windows attendu par Python.
///
/// Même table que `winerror_to_errno()` de CPython (`PC/errmap.h`). Testé sur toutes les
/// plateformes, car les codes Win32 ne sont produits qu'en compilation Windows.
#[cfg(any(windows, test))]
fn win32_to_errno(code: u32) -> u32 {
    const ENOENT: u32 = 2;
    const E2BIG: u32 = 7;
    const ENOEXEC: u32 = 8;
    const EBADF: u32 = 9;
    const ECHILD: u32 = 10;
    const EAGAIN: u32 = 11;
    const ENOMEM: u32 = 12;
    const EACCES: u32 = 13;
    const EEXIST: u32 = 17;
    const EXDEV: u32 = 18;
    const ENOTDIR: u32 = 20;
    const EINVAL: u32 = 22;
    const EMFILE: u32 = 24;
    const ENOSPC: u32 = 28;
    const EPIPE: u32 = 32;
    const ENOTEMPTY: u32 = 41; // valeur du CRT Windows (39 sous Linux)
    const EILSEQ: u32 = 42;
    const ETIMEDOUT: u32 = 138; // valeur du CRT Windows (110 sous Linux)
    match code {
        2 | 3 | 15 | 18 | 53 | 67 | 161 | 206 => ENOENT,
        10 => E2BIG,
        11 | 188..=202 => ENOEXEC,
        6 | 114 | 130 => EBADF,
        128 | 129 => ECHILD,
        89 | 164 | 215 => EAGAIN,
        7 | 8 | 9 | 1816 => ENOMEM,
        5 | 16 | 19..=36 | 65 | 82 | 83 | 108 | 132 | 158 | 167 => EACCES,
        80 | 183 => EEXIST,
        17 => EXDEV,
        267 => ENOTDIR,
        4 => EMFILE,
        112 => ENOSPC,
        109 | 232 => EPIPE,
        145 => ENOTEMPTY,
        1113 => EILSEQ,
        258 => ETIMEDOUT,
        _ => EINVAL,
    }
}

#[cfg(windows)]
fn os_errno(raw: i32) -> u32 {
    win32_to_errno(raw as u32)
}

#[cfg(not(windows))]
fn os_errno(raw: i32) -> u32 {
    raw as u32
}

fn io_failure(error: std::io::Error) -> FileOutcome {
    match error.raw_os_error() {
        Some(code) => FileOutcome::error(os_errno(code), None),
        None => FileOutcome::error(0, Some(error.to_string())),
    }
}

/// Attributs Windows d'un fichier ouvert sans suivre de point de réanalyse.
///
/// Utilisé par `open_regular` sous Windows et testé sur toutes les plateformes : les fichiers
/// cloud (OneDrive « à la demande ») portent un point de réanalyse sans le bit « name
/// surrogate » ; seuls les liens symboliques et jonctions doivent être refusés.
#[cfg(any(windows, test))]
mod windows_open {
    use super::FileOutcome;

    #[cfg(windows)]
    pub(crate) const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;
    #[cfg(windows)]
    pub(crate) const FILE_ATTRIBUTE_TAG_INFO: i32 = 9;
    const FILE_ATTRIBUTE_DIRECTORY: u32 = 0x0000_0010;
    const FILE_ATTRIBUTE_DEVICE: u32 = 0x0000_0040;
    const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0000_0400;
    const REPARSE_TAG_NAME_SURROGATE: u32 = 0x2000_0000;

    #[cfg(windows)]
    #[repr(C)]
    pub(crate) struct FileAttributeTagInfo {
        pub(crate) file_attributes: u32,
        pub(crate) reparse_tag: u32,
    }

    #[cfg(windows)]
    #[repr(C)]
    pub(crate) struct ByHandleFileInformation {
        pub(crate) file_attributes: u32,
        pub(crate) creation_time_low: u32,
        pub(crate) creation_time_high: u32,
        pub(crate) last_access_time_low: u32,
        pub(crate) last_access_time_high: u32,
        pub(crate) last_write_time_low: u32,
        pub(crate) last_write_time_high: u32,
        pub(crate) volume_serial_number: u32,
        pub(crate) file_size_high: u32,
        pub(crate) file_size_low: u32,
        pub(crate) number_of_links: u32,
        pub(crate) file_index_high: u32,
        pub(crate) file_index_low: u32,
    }

    #[cfg(windows)]
    extern "system" {
        pub(crate) fn GetFileInformationByHandleEx(
            file: *mut std::ffi::c_void,
            information_class: i32,
            information: *mut std::ffi::c_void,
            buffer_size: u32,
        ) -> i32;
        pub(crate) fn GetFileInformationByHandle(
            file: *mut std::ffi::c_void,
            information: *mut ByHandleFileInformation,
        ) -> i32;
    }

    #[cfg(windows)]
    pub(crate) fn handle_identity(
        file: &std::fs::File,
    ) -> std::io::Result<(u32, u32, u32, u32, u32)> {
        use std::os::windows::io::AsRawHandle;
        let mut info = ByHandleFileInformation {
            file_attributes: 0,
            creation_time_low: 0,
            creation_time_high: 0,
            last_access_time_low: 0,
            last_access_time_high: 0,
            last_write_time_low: 0,
            last_write_time_high: 0,
            volume_serial_number: 0,
            file_size_high: 0,
            file_size_low: 0,
            number_of_links: 0,
            file_index_high: 0,
            file_index_low: 0,
        };
        let ok = unsafe {
            GetFileInformationByHandle(file.as_raw_handle(), std::ptr::from_mut(&mut info))
        };
        if ok == 0 {
            return Err(std::io::Error::last_os_error());
        }
        if info.file_index_high == 0 && info.file_index_low == 0 {
            return Err(std::io::Error::other("identité de fichier indisponible"));
        }
        Ok((
            info.volume_serial_number,
            info.file_index_high,
            info.file_index_low,
            info.creation_time_high,
            info.creation_time_low,
        ))
    }

    pub(crate) fn check_attributes(
        path: &str,
        attributes: u32,
        reparse_tag: u32,
    ) -> Result<bool, FileOutcome> {
        let is_reparse = attributes & FILE_ATTRIBUTE_REPARSE_POINT != 0;
        if is_reparse && reparse_tag & REPARSE_TAG_NAME_SURROGATE != 0 {
            return Err(FileOutcome::error(
                0,
                Some(format!("lien symbolique refusé : {path}")),
            ));
        }
        if attributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_DEVICE) != 0 {
            return Err(FileOutcome::error(
                0,
                Some(format!("n'est pas un fichier régulier : {path}")),
            ));
        }
        Ok(is_reparse)
    }
}

/// Ouvre un fichier régulier sans suivre de lien symbolique et sans bloquer sur un tube.
fn open_regular(path: &str) -> Result<(File, u64), FileOutcome> {
    let metadata = match std::fs::symlink_metadata(path) {
        Ok(metadata) => metadata,
        Err(error) => return Err(io_failure(error)),
    };
    if metadata.file_type().is_symlink() {
        return Err(FileOutcome::error(
            0,
            Some(format!("lien symbolique refusé : {path}")),
        ));
    }
    // Contrôle avant ouverture : sous Windows, ouvrir un dossier échoue avec un accès refusé
    // au lieu de laisser le contrôle de type produire le même message qu'ailleurs. Un fichier
    // cloud peut aussi être un point de réanalyse : le contrôle précis se fait après ouverture.
    #[cfg(not(windows))]
    if !metadata.file_type().is_file() {
        return Err(FileOutcome::error(
            0,
            Some(format!("n'est pas un fichier régulier : {path}")),
        ));
    }
    #[cfg(windows)]
    if metadata.file_type().is_dir() {
        return Err(FileOutcome::error(
            0,
            Some(format!("n'est pas un fichier régulier : {path}")),
        ));
    }
    #[cfg(unix)]
    let opened = {
        use std::os::unix::fs::OpenOptionsExt;
        OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)
    };
    #[cfg(windows)]
    let opened = {
        use std::os::windows::fs::OpenOptionsExt;
        // Ouvre le point de réanalyse lui-même, sans suivre un lien ou une jonction créé
        // entre le contrôle précédent et l'ouverture (course TOCTOU).
        OpenOptions::new()
            .read(true)
            .custom_flags(windows_open::FILE_FLAG_OPEN_REPARSE_POINT)
            .open(path)
    };
    #[cfg(not(any(unix, windows)))]
    let opened = OpenOptions::new().read(true).open(path);
    let file = match opened {
        Ok(file) => file,
        Err(error) => {
            #[cfg(unix)]
            if error.raw_os_error() == Some(libc::ELOOP) {
                return Err(FileOutcome::error(
                    0,
                    Some(format!("lien symbolique refusé : {path}")),
                ));
            }
            return Err(io_failure(error));
        }
    };
    #[cfg(windows)]
    let (file, file_len) = {
        use std::os::windows::io::AsRawHandle;
        let mut info = windows_open::FileAttributeTagInfo {
            file_attributes: 0,
            reparse_tag: 0,
        };
        let ok = unsafe {
            windows_open::GetFileInformationByHandleEx(
                file.as_raw_handle(),
                windows_open::FILE_ATTRIBUTE_TAG_INFO,
                std::ptr::from_mut(&mut info).cast(),
                std::mem::size_of::<windows_open::FileAttributeTagInfo>() as u32,
            )
        };
        if ok == 0 {
            return Err(io_failure(std::io::Error::last_os_error()));
        }
        let is_reparse =
            windows_open::check_attributes(path, info.file_attributes, info.reparse_tag)?;
        let file = if is_reparse {
            // Un point de réanalyse non-lien (déduplication, cloud) ne doit pas être lu à
            // travers le handle ouvert sur le point lui-même : on rouvre sans le drapeau,
            // puis on vérifie que le handle désigne toujours le même fichier.
            let expected = match windows_open::handle_identity(&file) {
                Ok(identity) => identity,
                Err(_) => {
                    return Err(FileOutcome::error(0, Some(RETRY_MARKER.to_string())));
                }
            };
            drop(file);
            let reopened = match OpenOptions::new().read(true).open(path) {
                Ok(handle) => handle,
                Err(_) => {
                    return Err(FileOutcome::error(0, Some(RETRY_MARKER.to_string())));
                }
            };
            match windows_open::handle_identity(&reopened) {
                Ok(actual) if actual == expected => reopened,
                _ => {
                    return Err(FileOutcome::error(0, Some(RETRY_MARKER.to_string())));
                }
            }
        } else {
            file
        };
        let file_len = match file.metadata() {
            Ok(actual) => actual.len(),
            Err(error) => return Err(io_failure(error)),
        };
        (file, file_len)
    };
    #[cfg(not(windows))]
    let file_len = match file.metadata() {
        Ok(actual) if actual.file_type().is_file() => actual.len(),
        Ok(_) => {
            return Err(FileOutcome::error(
                0,
                Some(format!("n'est pas un fichier régulier : {path}")),
            ));
        }
        Err(error) => return Err(io_failure(error)),
    };
    Ok((file, file_len))
}

/// Lit jusqu'à `amount` octets (ou la fin du fichier) et met à jour BLAKE2b par blocs de 64 Kio.
///
/// Retourne `Ok(false)` si l'annulation est demandée pendant la lecture.
fn hash_amount(
    state: &mut blake2b_simd::State,
    file: &mut File,
    amount: u64,
    buffer: &mut [u8],
    cancel: &CancelShared,
) -> std::io::Result<bool> {
    let mut remaining = amount;
    while remaining > 0 {
        if cancel.check() {
            return Ok(false);
        }
        let wanted = remaining.min(buffer.len() as u64) as usize;
        let read = file.read(&mut buffer[..wanted])?;
        if read == 0 {
            break;
        }
        state.update(&buffer[..read]);
        remaining -= read as u64;
    }
    Ok(true)
}

/// Hache exactement `expected` octets, sans jamais lire au-delà.
///
/// Une croissance ou une troncature pendant la lecture est refusée : le hachage d'un fichier
/// agrandi en cours de route ne peut pas consommer un flux sans fin. Retourne `Ok(false)` si
/// l'annulation est demandée entre deux blocs.
fn hash_exact_len(
    state: &mut blake2b_simd::State,
    reader: &mut impl Read,
    expected: u64,
    cancel: &CancelShared,
) -> std::io::Result<bool> {
    let mut buffer = [0u8; 64 * 1024];
    let mut total = 0u64;
    loop {
        if cancel.check() {
            return Ok(false);
        }
        let read = reader.read(&mut buffer)?;
        if read == 0 {
            break;
        }
        total = total.checked_add(read as u64).ok_or_else(|| {
            std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                format!("taille modifiée pendant la lecture (attendue {expected})"),
            )
        })?;
        if total > expected {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                format!(
                    "taille modifiée pendant la lecture (attendue {expected}, au moins {total} lus)"
                ),
            ));
        }
        state.update(&buffer[..read]);
    }
    if total != expected {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            format!("taille modifiée pendant la lecture (attendue {expected}, {total} lus)"),
        ));
    }
    Ok(true)
}

fn digest_one(
    path: &str,
    kind: DigestKind,
    size: Option<u64>,
    limit: u64,
    sample: u64,
    max_full_bytes: u64,
    cancel: &CancelShared,
) -> Option<FileOutcome> {
    let (mut file, file_len) = match open_regular(path) {
        Ok(opened) => opened,
        Err(outcome) => return Some(outcome),
    };
    match kind {
        DigestKind::Full => {
            if let Some(expected) = size {
                if file_len != expected {
                    return Some(FileOutcome::error(
                        0,
                        Some(format!(
                            "taille modifiée depuis l'inventaire : {path} (attendue {expected}, réelle {file_len})"
                        )),
                    ));
                }
            }
            if max_full_bytes > 0 && file_len > max_full_bytes {
                return Some(FileOutcome::error(0, Some(RETRY_MARKER.to_string())));
            }
            let mut state = Params::new().hash_length(32).to_state();
            match hash_exact_len(&mut state, &mut file, file_len, cancel) {
                Ok(true) => {}
                Ok(false) => return None,
                Err(error) => {
                    if error.kind() == std::io::ErrorKind::InvalidData {
                        return Some(FileOutcome::error(0, Some(format!("{error} : {path}"))));
                    }
                    return Some(io_failure(error));
                }
            }
            match file.metadata() {
                Ok(actual) if actual.len() != file_len => {
                    return Some(FileOutcome::error(
                        0,
                        Some(format!(
                            "taille modifiée pendant la lecture : {path} (attendue {file_len}, réelle {})",
                            actual.len()
                        )),
                    ));
                }
                Ok(_) => {}
                Err(error) => return Some(io_failure(error)),
            }
            Some(FileOutcome {
                digest: Some(state.finalize().to_hex().to_string()),
                full: true,
                error_code: 0,
                error_message: None,
            })
        }
        DigestKind::Quick => {
            let size = size.unwrap_or(0);
            if file_len != size {
                return Some(FileOutcome::error(
                    0,
                    Some(format!(
                        "taille modifiée depuis l'inventaire : {path} (attendue {size}, réelle {file_len})"
                    )),
                ));
            }
            let mut buffer = [0u8; 64 * 1024];
            let outcome = if size <= limit {
                let mut state = Params::new().hash_length(32).to_state();
                match hash_amount(&mut state, &mut file, size, &mut buffer, cancel) {
                    Ok(true) => {}
                    Ok(false) => return None,
                    Err(error) => return Some(io_failure(error)),
                }
                FileOutcome {
                    digest: Some(state.finalize().to_hex().to_string()),
                    full: true,
                    error_code: 0,
                    error_message: None,
                }
            } else {
                let mut state = Params::new().hash_length(16).to_state();
                state.update(&size.to_le_bytes());
                match hash_amount(&mut state, &mut file, sample, &mut buffer, cancel) {
                    Ok(true) => {}
                    Ok(false) => return None,
                    Err(error) => return Some(io_failure(error)),
                }
                let middle = (size / 2).saturating_sub(sample / 2);
                if let Err(error) = file.seek(SeekFrom::Start(middle)) {
                    return Some(io_failure(error));
                }
                match hash_amount(&mut state, &mut file, sample, &mut buffer, cancel) {
                    Ok(true) => {}
                    Ok(false) => return None,
                    Err(error) => return Some(io_failure(error)),
                }
                let end = size.saturating_sub(sample);
                if let Err(error) = file.seek(SeekFrom::Start(end)) {
                    return Some(io_failure(error));
                }
                match hash_amount(&mut state, &mut file, sample, &mut buffer, cancel) {
                    Ok(true) => {}
                    Ok(false) => return None,
                    Err(error) => return Some(io_failure(error)),
                }
                FileOutcome {
                    digest: Some(state.finalize().to_hex().to_string()),
                    full: false,
                    error_code: 0,
                    error_message: None,
                }
            };
            match file.metadata() {
                Ok(actual) if actual.len() != size => Some(FileOutcome::error(
                    0,
                    Some(format!(
                        "taille modifiée pendant la lecture : {path} (attendue {size}, réelle {})",
                        actual.len()
                    )),
                )),
                Ok(_) => Some(outcome),
                Err(error) => Some(io_failure(error)),
            }
        }
    }
}

/// Hache un lot de fichiers sur plusieurs threads (mêmes calculs que `full_digest` /
/// `quick_digest`), en ouvrant chaque fichier sans suivre de lien symbolique.
///
/// Retourne, pour chaque chemin, `(empreinte ou None, complète, code d'erreur, message)`.
/// `sizes` est obligatoire en mode `quick` (taille connue de l'inventaire, comme `quick_digest`).
/// Un code d'erreur nul avec un message décrit un refus (lien symbolique, fichier non régulier) ;
/// un code non nul est un errno système (sous Windows, le code Win32 est traduit vers l'errno
/// du CRT attendu par Python). Aucune exception Python n'est levée par fichier.
/// Avec `cancel`, le lot entier est traité en un appel et le rappel est interrogé
/// périodiquement ; une annulation renvoie `None`, une exception du rappel remonte.
type DigestBatch = Vec<(Option<String>, bool, u32, Option<String>)>;

#[pyfunction]
#[pyo3(signature = (paths, mode, sizes=None, limit=0, sample=0, workers=1, max_full_bytes=0, cancel=None))]
#[allow(clippy::too_many_arguments)] // paramètres positionnels imposés par la signature Python
fn digest_files(
    py: Python<'_>,
    paths: Vec<String>,
    mode: &str,
    sizes: Option<Vec<u64>>,
    limit: u64,
    sample: u64,
    workers: usize,
    max_full_bytes: u64,
    cancel: Option<&Bound<'_, PyAny>>,
) -> PyResult<Option<DigestBatch>> {
    let kind = match mode {
        "full" => DigestKind::Full,
        "quick" => DigestKind::Quick,
        other => {
            return Err(PyValueError::new_err(format!(
                "mode inconnu (full ou quick attendu) : {other}"
            )));
        }
    };
    let sizes = match (kind, sizes) {
        (DigestKind::Quick, Some(list)) => {
            if list.len() != paths.len() {
                return Err(PyValueError::new_err(
                    "sizes doit avoir la même longueur que paths",
                ));
            }
            Some(list)
        }
        (DigestKind::Quick, None) => {
            return Err(PyValueError::new_err("sizes est obligatoire en mode quick"));
        }
        (DigestKind::Full, Some(list)) => {
            if list.len() != paths.len() {
                return Err(PyValueError::new_err(
                    "sizes doit avoir la même longueur que paths",
                ));
            }
            Some(list)
        }
        (DigestKind::Full, None) => None,
    };
    let n = paths.len();
    if n == 0 {
        return Ok(Some(Vec::new()));
    }
    let cancellation = CancelShared::new(cancel);
    if cancellation.check() {
        if let Some(error) = cancellation.take_error() {
            return Err(error);
        }
        return Ok(None);
    }
    let available = std::thread::available_parallelism()
        .map(|value| value.get())
        .unwrap_or(1);
    let thread_count = bounded_threads(workers, n, available);
    let next = AtomicUsize::new(0);
    let results: Vec<Mutex<Option<FileOutcome>>> = (0..n).map(|_| Mutex::new(None)).collect();
    let panicked = py.detach(|| {
        let mut had_panic = false;
        let next_ref = &next;
        let results_ref = &results;
        let paths_ref = &paths;
        let sizes_ref = &sizes;
        let cancellation_ref = &cancellation;
        let work = |index: usize| {
            let size = sizes_ref.as_ref().map(|list| list[index]);
            let outcome = digest_one(
                &paths_ref[index],
                kind,
                size,
                limit,
                sample,
                max_full_bytes,
                cancellation_ref,
            );
            if let Some(outcome) = outcome {
                if let Ok(mut slot) = results_ref[index].lock() {
                    *slot = Some(outcome);
                }
            }
        };
        let worker = || loop {
            if cancellation_ref.check() {
                break;
            }
            let index = next_ref.fetch_add(1, Ordering::Relaxed);
            if index >= n {
                break;
            }
            work(index);
            if cancellation_ref.is_cancelled() {
                break;
            }
        };
        if thread_count <= 1 {
            if std::panic::catch_unwind(std::panic::AssertUnwindSafe(worker)).is_err() {
                had_panic = true;
            }
        } else {
            std::thread::scope(|scope| {
                let mut handles = Vec::with_capacity(thread_count);
                for _ in 0..thread_count {
                    // Création faillible : si le système refuse un thread, les autres
                    // (ou le thread courant) traitent la file, sans panique PyO3.
                    match std::thread::Builder::new()
                        .name("azimut-digest".into())
                        .spawn_scoped(scope, worker)
                    {
                        Ok(handle) => handles.push(handle),
                        Err(_) => break,
                    }
                }
                if handles.is_empty()
                    && std::panic::catch_unwind(std::panic::AssertUnwindSafe(worker)).is_err()
                {
                    had_panic = true;
                }
                for handle in handles {
                    if handle.join().is_err() {
                        had_panic = true;
                    }
                }
            });
        }
        had_panic
    });
    if let Some(error) = cancellation.take_error() {
        return Err(error);
    }
    if panicked {
        return Err(PyRuntimeError::new_err(
            "échec interne du hachage parallèle",
        ));
    }
    if cancellation.is_cancelled() {
        return Ok(None);
    }
    let mut output = Vec::with_capacity(n);
    for slot in results {
        let outcome = slot
            .into_inner()
            .map_err(|_| PyRuntimeError::new_err("état interne du hachage corrompu"))?
            .ok_or_else(|| PyRuntimeError::new_err("résultat de hachage manquant"))?;
        output.push((
            outcome.digest,
            outcome.full,
            outcome.error_code,
            outcome.error_message,
        ));
    }
    Ok(Some(output))
}

#[pymodule]
fn _native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("API_VERSION", API_VERSION)?;
    module.add_function(wrap_pyfunction!(blake2b_file, module)?)?;
    module.add_function(wrap_pyfunction!(quick_digest, module)?)?;
    module.add_function(wrap_pyfunction!(similar_groups, module)?)?;
    module.add_function(wrap_pyfunction!(pair_visual_images, module)?)?;
    module.add_function(wrap_pyfunction!(digest_files, module)?)?;
    module.add_function(wrap_pyfunction!(probe::image_probe, module)?)?;
    module.add_function(wrap_pyfunction!(probe::image_probe_many, module)?)?;
    module.add_function(wrap_pyfunction!(probe::media_duration, module)?)?;
    module.add_function(wrap_pyfunction!(probe::media_duration_many, module)?)?;
    module.add_function(wrap_pyfunction!(inventory::dedup_inventory, module)?)?;
    Ok(())
}

/// Petits utilitaires de test : dossier temporaire supprimé automatiquement.
#[cfg(test)]
pub(crate) mod test_support {
    use std::fs;
    use std::path::{Path, PathBuf};
    use std::sync::atomic::{AtomicUsize, Ordering};

    static NEXT: AtomicUsize = AtomicUsize::new(0);

    pub(crate) struct TempDir(PathBuf);

    impl TempDir {
        pub(crate) fn new(label: &str) -> Self {
            let id = NEXT.fetch_add(1, Ordering::Relaxed);
            let path = std::env::temp_dir().join(format!(
                "azimut-core-{}-{}-{id}",
                std::process::id(),
                label
            ));
            fs::create_dir_all(&path).expect("dossier temporaire créé");
            Self(path)
        }

        pub(crate) fn path(&self) -> &Path {
            &self.0
        }

        pub(crate) fn write(&self, name: &str, data: &[u8]) -> PathBuf {
            let path = self.0.join(name);
            fs::write(&path, data).expect("fichier temporaire écrit");
            path
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::test_support::TempDir;
    use super::*;

    #[test]
    fn open_regular_accepte_un_fichier_et_refuse_dossier_absent() {
        let folder = TempDir::new("open-regular");
        let file = folder.write("donnees.bin", b"abcdef");
        let (mut handle, len) = open_regular(file.to_str().unwrap()).expect("fichier accepté");
        assert_eq!(len, 6);
        let mut content = String::new();
        handle.read_to_string(&mut content).unwrap();
        assert_eq!(content, "abcdef");
        assert!(open_regular(folder.path().to_str().unwrap()).is_err());
        let missing = folder.path().join("absent.bin");
        assert!(open_regular(missing.to_str().unwrap()).is_err());
    }

    #[cfg(unix)]
    #[test]
    fn open_regular_refuse_un_lien_symbolique() {
        use std::os::unix::fs::symlink;
        let folder = TempDir::new("open-lien");
        let target = folder.write("cible.bin", b"abcdef");
        let link = folder.path().join("lien.bin");
        symlink(&target, &link).unwrap();
        let error = open_regular(link.to_str().unwrap()).expect_err("lien refusé");
        assert_eq!(error.error_code, 0);
        assert!(error
            .error_message
            .unwrap_or_default()
            .contains("lien symbolique"));
    }

    #[test]
    fn windows_attributs_refuse_liens_mais_accepte_fichiers_cloud() {
        let link = windows_open::check_attributes("lien", 0x420, 0xA000_000C)
            .expect_err("lien symbolique refusé");
        assert!(link
            .error_message
            .unwrap_or_default()
            .contains("lien symbolique"));
        let junction = windows_open::check_attributes("jonction", 0x400, 0xA000_0003)
            .expect_err("jonction refusée");
        assert!(junction
            .error_message
            .unwrap_or_default()
            .contains("lien symbolique"));
        assert!(windows_open::check_attributes("cloud", 0x420, 0x9000_001A).is_ok());
        assert!(windows_open::check_attributes("normal", 0x80, 0).is_ok());
        let folder =
            windows_open::check_attributes("dossier", 0x10, 0).expect_err("dossier refusé");
        assert!(folder
            .error_message
            .unwrap_or_default()
            .contains("fichier régulier"));
        assert!(windows_open::check_attributes("device", 0x40, 0).is_err());
    }

    #[test]
    fn hash_exact_len_refuse_croissance_et_troncature() {
        let cancel = CancelShared::new(None);
        let mut state = Params::new().hash_length(32).to_state();
        let mut growing = std::io::repeat(0u8);
        let error = hash_exact_len(&mut state, &mut growing, 1024 * 1024, &cancel)
            .expect_err("croissance refusée");
        assert_eq!(error.kind(), std::io::ErrorKind::InvalidData);

        let mut short = &b"abc"[..];
        let mut state = Params::new().hash_length(32).to_state();
        let error = hash_exact_len(&mut state, &mut short, 6, &cancel)
            .expect_err("troncature refusée");
        assert_eq!(error.kind(), std::io::ErrorKind::InvalidData);

        let mut exact = &b"abcdef"[..];
        let mut state = Params::new().hash_length(32).to_state();
        assert!(hash_exact_len(&mut state, &mut exact, 6, &cancel)
            .expect("taille exacte acceptée"));
    }

    #[test]
    fn threads_bornes_par_coeurs_et_taille_du_lot() {
        assert_eq!(bounded_threads(0, 100, 8), 8);
        assert_eq!(bounded_threads(1000, 100, 8), 32);
        assert_eq!(bounded_threads(1000, 3, 8), 3);
        assert_eq!(bounded_threads(2, 10, 8), 2);
        assert_eq!(bounded_threads(0, 0, 8), 0);
        assert_eq!(bounded_threads(5, 10, 0), 4);
    }

    #[test]
    fn win32_codes_erreur_traduits_comme_cpython() {
        assert_eq!(win32_to_errno(2), 2);
        assert_eq!(win32_to_errno(3), 2);
        assert_eq!(win32_to_errno(5), 13);
        assert_eq!(win32_to_errno(32), 13);
        assert_eq!(win32_to_errno(112), 28);
        assert_eq!(win32_to_errno(145), 41);
        assert_eq!(win32_to_errno(267), 20);
        assert_eq!(win32_to_errno(183), 17);
        assert_eq!(win32_to_errno(1113), 42);
        assert_eq!(win32_to_errno(258), 138);
        assert_eq!(win32_to_errno(9999), 22);
    }
}
