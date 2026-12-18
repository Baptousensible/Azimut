//! Accélérateur natif optionnel d'Azimut (extension `azimut._native`).
//!
//! Trois fonctions pures, utilisées seulement si l'extension est chargée ; le repli
//! Python des moteurs Dedup et Scope produit exactement le même résultat :
//! - `blake2b_file` : BLAKE2b-256 d'un fichier déjà ouvert, en blocs de 1 Mio ;
//! - `quick_digest` : empreinte rapide (échantillons début, milieu et fin) ;
//! - `similar_groups` : composantes connexes de dHash 64 bits à tolérance près,
//!   puis grappes en étoile autour du meilleur exemplaire.

use std::collections::HashMap;

use blake2b_simd::Params;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

/// Taille d'un bloc lu sur le fichier (même valeur que `CONTENT_BLOCK` de Scope et `BLOCK` de Dedup).
const BLOCK_SIZE: usize = 1024 * 1024;
/// Tolérance maximale des moteurs Python (`MAX_TOLERANCE`) : au-delà, le découpage en tranches
/// de 64 bits ne garantit plus qu'une paire proche partage une tranche.
const MAX_TOLERANCE: u32 = 7;
/// Au-delà, l'arbre BK remplace la comparaison deux à deux (`BKTREE_THRESHOLD`).
const BK_TREE_THRESHOLD: usize = 256;

/// Met à jour un état BLAKE2b avec un bloc lu sur `handle`, Hors GIL.
fn update_from_read(
    state: &mut blake2b_simd::State,
    py: Python<'_>,
    handle: &Bound<'_, PyAny>,
    amount: u64,
) -> PyResult<()> {
    let data = handle.call_method1("read", (amount,))?;
    let bytes = data.cast::<PyBytes>()?;
    let slice = bytes.as_bytes();
    py.detach(|| {
        state.update(slice);
    });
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
    if size <= limit {
        let mut state = Params::new().hash_length(32).to_state();
        update_from_read(&mut state, py, handle, size)?;
        return Ok((state.finalize().to_hex().to_string(), true));
    }
    let mut state = Params::new().hash_length(16).to_state();
    state.update(&size.to_le_bytes());
    update_from_read(&mut state, py, handle, sample)?;
    let middle = (size / 2).saturating_sub(sample / 2);
    handle.call_method1("seek", (middle,))?;
    update_from_read(&mut state, py, handle, sample)?;
    let end = size.saturating_sub(sample);
    handle.call_method1("seek", (end,))?;
    update_from_read(&mut state, py, handle, sample)?;
    Ok((state.finalize().to_hex().to_string(), false))
}

/// Appelle le rappel d'annulation (`hooks.check` ou `cancel`) : une exception Python remonte.
fn checkpoint(cancel: &Option<&Bound<'_, PyAny>>) -> PyResult<()> {
    if let Some(callback) = cancel {
        callback.call0()?;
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
            self.nodes.push(BkNode { key, values: vec![value], children: Vec::new() });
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
                self.nodes.push(BkNode { key, values: vec![value], children: Vec::new() });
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
    let order = match order {
        Some(list) => {
            if list.len() != n {
                return Err(PyValueError::new_err(
                    "order doit contenir chaque indice une seule fois",
                ));
            }
            let mut seen = vec![false; n];
            for &idx in &list {
                if idx >= n || seen[idx] {
                    return Err(PyValueError::new_err(
                        "order doit contenir chaque indice une seule fois",
                    ));
                }
                seen[idx] = true;
            }
            list
        }
        None => (0..n).collect(),
    };
    checkpoint(&check)?;
    if n == 0 {
        return Ok((Vec::new(), Vec::new(), 0));
    }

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
        let chunk_values: Vec<Vec<u64>> = rep_hashes
            .iter()
            .map(|&hash| chunks.iter().map(|&(shift, mask)| (hash >> shift) & mask).collect())
            .collect();
        let mut buckets: HashMap<(usize, u64), Vec<usize>> = HashMap::new();
        for (position, values) in chunk_values.iter().enumerate() {
            for (chunk, &value) in values.iter().enumerate() {
                buckets.entry((chunk, value)).or_default().push(position);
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
            checkpoint(&check)?;
            let chunk = key.0;
            if members.len() > BK_TREE_THRESHOLD {
                // Gros paquet : l'arbre BK ne visite que les empreintes à distance <= tolérance.
                let mut tree = BkTree::new();
                for (pos, &position) in members.iter().enumerate() {
                    if pos % 128 == 0 {
                        checkpoint(&check)?;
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
                    let va = &chunk_values[ia];
                    if a % 128 == 0 {
                        checkpoint(&check)?;
                    }
                    for &ib in &members[a + 1..] {
                        if (ha ^ rep_hashes[ib]).count_ones() > tolerance {
                            continue;
                        }
                        if chunk > 0 {
                            let vb = &chunk_values[ib];
                            if (0..chunk).any(|earlier| va[earlier] == vb[earlier]) {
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
    for position in 0..m {
        let root = find(&mut parent, position);
        let component = if rep_to_component[root] == usize::MAX {
            let id = components.len();
            rep_to_component[root] = id;
            components.push(Vec::new());
            id
        } else {
            rep_to_component[root]
        };
        component_of[position] = component;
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
            checkpoint(&check)?;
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
                            && (hashes[component[local]] ^ anchor_hash).count_ones() <= tolerance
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
}

#[pymodule]
fn _native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(blake2b_file, module)?)?;
    module.add_function(wrap_pyfunction!(quick_digest, module)?)?;
    module.add_function(wrap_pyfunction!(similar_groups, module)?)?;
    Ok(())
}
