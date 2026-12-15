# Traductions en attente

26 langues à traduire, 4836 entrées.
L'anglais est complet ; les autres langues affichent l'anglais pour les entrées en attente.
Chaque catalogue contient les mêmes entrées, marquées `unfinished` : celles qui
portent une proposition l'affichent déjà.

Un tag de release lance `python tools/update_translations.py --missing --fallback` :
tant que l'anglais (repli) n'est pas complet, la CI refuse les paquets. Les autres
langues peuvent rester partielles : elles affichent l'anglais pour ces entrées.

| Langue | Code | Entrées | Liste |
|---|---|---|---|
| العربية | `ar` | 186 | [ar.md](ar.md) |
| Čeština | `cs` | 186 | [cs.md](cs.md) |
| Dansk | `da` | 186 | [da.md](da.md) |
| Deutsch | `de` | 186 | [de.md](de.md) |
| Ελληνικά | `el` | 186 | [el.md](el.md) |
| English | `en` | 0 | [en.md](en.md) |
| Español | `es` | 186 | [es.md](es.md) |
| Suomi | `fi` | 186 | [fi.md](fi.md) |
| עברית | `he` | 186 | [he.md](he.md) |
| हिन्दी | `hi` | 186 | [hi.md](hi.md) |
| Magyar | `hu` | 186 | [hu.md](hu.md) |
| Italiano | `it` | 186 | [it.md](it.md) |
| 日本語 | `ja` | 186 | [ja.md](ja.md) |
| 한국어 | `ko` | 186 | [ko.md](ko.md) |
| Norsk bokmål | `nb` | 186 | [nb.md](nb.md) |
| Nederlands | `nl` | 186 | [nl.md](nl.md) |
| Polski | `pl` | 186 | [pl.md](pl.md) |
| Português | `pt` | 186 | [pt.md](pt.md) |
| Português (Brasil) | `pt-BR` | 186 | [pt-BR.md](pt-BR.md) |
| Română | `ro` | 186 | [ro.md](ro.md) |
| Русский | `ru` | 186 | [ru.md](ru.md) |
| Svenska | `sv` | 186 | [sv.md](sv.md) |
| Türkçe | `tr` | 186 | [tr.md](tr.md) |
| Українська | `uk` | 186 | [uk.md](uk.md) |
| Tiếng Việt | `vi` | 186 | [vi.md](vi.md) |
| 简体中文 | `zh-Hans` | 186 | [zh-Hans.md](zh-Hans.md) |
| 繁體中文 | `zh-Hant` | 186 | [zh-Hant.md](zh-Hant.md) |

Régénérez ces listes avec `python tools/update_translations.py --lists` après une
mise à jour des catalogues.
