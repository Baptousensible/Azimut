# Traductions en attente

27 langues, 4671 traductions à écrire. Chaque catalogue
contient les mêmes entrées, marquées `unfinished` : elles s'affichent en français
tant qu'elles ne sont pas traduites.

Un tag de release lance `python tools/update_translations.py --missing --strict` :
tant qu'une entrée reste sans traduction, la CI refuse de construire les paquets.

| Langue | Code | Entrées | Liste |
|---|---|---|---|
| العربية | `ar` | 173 | [ar.md](ar.md) |
| Čeština | `cs` | 173 | [cs.md](cs.md) |
| Dansk | `da` | 173 | [da.md](da.md) |
| Deutsch | `de` | 173 | [de.md](de.md) |
| Ελληνικά | `el` | 173 | [el.md](el.md) |
| English | `en` | 173 | [en.md](en.md) |
| Español | `es` | 173 | [es.md](es.md) |
| Suomi | `fi` | 173 | [fi.md](fi.md) |
| עברית | `he` | 173 | [he.md](he.md) |
| हिन्दी | `hi` | 173 | [hi.md](hi.md) |
| Magyar | `hu` | 173 | [hu.md](hu.md) |
| Italiano | `it` | 173 | [it.md](it.md) |
| 日本語 | `ja` | 173 | [ja.md](ja.md) |
| 한국어 | `ko` | 173 | [ko.md](ko.md) |
| Norsk bokmål | `nb` | 173 | [nb.md](nb.md) |
| Nederlands | `nl` | 173 | [nl.md](nl.md) |
| Polski | `pl` | 173 | [pl.md](pl.md) |
| Português | `pt` | 173 | [pt.md](pt.md) |
| Português (Brasil) | `pt-BR` | 173 | [pt-BR.md](pt-BR.md) |
| Română | `ro` | 173 | [ro.md](ro.md) |
| Русский | `ru` | 173 | [ru.md](ru.md) |
| Svenska | `sv` | 173 | [sv.md](sv.md) |
| Türkçe | `tr` | 173 | [tr.md](tr.md) |
| Українська | `uk` | 173 | [uk.md](uk.md) |
| Tiếng Việt | `vi` | 173 | [vi.md](vi.md) |
| 简体中文 | `zh-Hans` | 173 | [zh-Hans.md](zh-Hans.md) |
| 繁體中文 | `zh-Hant` | 173 | [zh-Hant.md](zh-Hant.md) |

Pour vérifier localement : `python tools/update_translations.py --stats` (avancement)
et `python tools/update_translations.py --missing --strict` (code retour 1 s'il
reste une traduction). Après traduction, recompilez avec
`python tools/update_translations.py --release`.
