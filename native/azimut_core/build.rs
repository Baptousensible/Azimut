//! Options d'édition de liens propres aux extensions Python.
//!
//! Sur macOS, une extension ne doit pas être liée à libpython : les symboles Python sont
//! résolus à l'exécution par l'interpréteur hôte (`-undefined dynamic_lookup`). PyO3 0.30
//! ne passe plus ces options lui-même, il faut les demander depuis le build script du crate.
//! `native/build.py` définit `PYO3_BUILD_EXTENSION_MODULE=1` pour l'extension distribuée ;
//! `cargo test` sans cette variable lie libpython et peut donc exécuter les tests unitaires.

fn main() {
    pyo3_build_config::add_extension_module_link_args();
}
