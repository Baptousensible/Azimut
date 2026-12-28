# Traductions en attente

26 langues à traduire, 728 entrées.
L'anglais est complet ; les autres langues affichent l'anglais pour les entrées en attente.
Chaque catalogue contient les mêmes entrées, marquées `unfinished` : celles qui
portent une proposition l'affichent déjà.

Un tag de release lance `python tools/update_translations.py --missing --fallback` :
tant que l'anglais (repli) n'est pas complet, la CI refuse les paquets. Les autres
langues peuvent rester partielles : elles affichent l'anglais pour ces entrées.

| Langue | Code | Entrées | Liste |
|---|---|---|---|
| العربية | `ar` | 28 | [ar.md](ar.md) |
| Čeština | `cs` | 28 | [cs.md](cs.md) |
| Dansk | `da` | 28 | [da.md](da.md) |
| Deutsch | `de` | 28 | [de.md](de.md) |
| Ελληνικά | `el` | 28 | [el.md](el.md) |
| English | `en` | 0 | [en.md](en.md) |
| Español | `es` | 28 | [es.md](es.md) |
| Suomi | `fi` | 28 | [fi.md](fi.md) |
| עברית | `he` | 28 | [he.md](he.md) |
| हिन्दी | `hi` | 28 | [hi.md](hi.md) |
| Magyar | `hu` | 28 | [hu.md](hu.md) |
| Italiano | `it` | 28 | [it.md](it.md) |
| 日本語 | `ja` | 28 | [ja.md](ja.md) |
| 한국어 | `ko` | 28 | [ko.md](ko.md) |
| Norsk bokmål | `nb` | 28 | [nb.md](nb.md) |
| Nederlands | `nl` | 28 | [nl.md](nl.md) |
| Polski | `pl` | 28 | [pl.md](pl.md) |
| Português | `pt` | 28 | [pt.md](pt.md) |
| Português (Brasil) | `pt-BR` | 28 | [pt-BR.md](pt-BR.md) |
| Română | `ro` | 28 | [ro.md](ro.md) |
| Русский | `ru` | 28 | [ru.md](ru.md) |
| Svenska | `sv` | 28 | [sv.md](sv.md) |
| Türkçe | `tr` | 28 | [tr.md](tr.md) |
| Українська | `uk` | 28 | [uk.md](uk.md) |
| Tiếng Việt | `vi` | 28 | [vi.md](vi.md) |
| 简体中文 | `zh-Hans` | 28 | [zh-Hans.md](zh-Hans.md) |
| 繁體中文 | `zh-Hant` | 28 | [zh-Hant.md](zh-Hant.md) |

Régénérez ces listes avec `python tools/update_translations.py --lists` après une
mise à jour des catalogues.
