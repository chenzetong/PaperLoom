# Third-Party Notices

PaperLoom is MIT-licensed (see [LICENSE](LICENSE)). Its Radar module is evolved from [yanggoumao2/paperscroll](https://github.com/yanggoumao2/paperscroll) (MIT, Copyright © 2026 Kunyu Yang) and integrates via public v2 HTTP/SSE APIs with [friskit-china/academate-paper-server](https://github.com/friskit-china/academate-paper-server) (MIT).

## Bundled in this repository

| Component | Where | License |
|---|---|---|
| Crimson Pro (fonts) | `radar/web/fonts/CrimsonPro-*.woff2` | SIL Open Font License 1.1 — © The Crimson Pro Project Authors |
| Atkinson Hyperlegible (fonts) | `radar/web/fonts/AtkinsonHyperlegible-*.woff2` | SIL Open Font License 1.1 — © Braille Institute of America |
| IBM Plex Mono (fonts) | `radar/web/fonts/IBMPlexMono-*.woff2` | SIL Open Font License 1.1 — © IBM Corp. |
| hyphen (JavaScript hyphenation) | `radar/web/vendor/hyphen.js` | ISC — © Yevhen Tiurin, see `radar/web/vendor/hyphen-LICENSE.txt` |
| en-US hyphenation patterns | `radar/web/vendor/hyphen-en-us.js` | Distributed with the `hyphen` npm package (ISC); patterns originate from TeX `hyph-utf8` (`hyph-en-us`) |
| Venue level table | `radar/paperscroll/venue_tiers.json` | Derived from the CCF recommended list via [CCFrank4dblp](https://github.com/WenyanLiu/CCFrank4dblp) (MIT) and [CORE/ICORE](https://portal.core.edu.au/conf-ranks/) conference exports |

The font files are subsets of the official releases; the full OFL text is at <https://openfontlicense.org>.

## Installed at build time / runtime

| Component | License |
|---|---|
| `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (default local CPU embedding model via `fastembed`) | Apache-2.0 |
| FastAPI, Uvicorn, httpx, NumPy, fastembed, Pillow, cryptography, pywebpush | MIT / BSD / Apache-2.0 / HPND |
| Caddy, ntfy (optional Docker Compose profiles) | Apache-2.0 |

## Data sources

- **arXiv** — metadata via the arXiv API, figures from arXiv HTML. Thank you to arXiv for use of its open access interoperability. Paper content remains © its authors under each paper's chosen license.
- **OpenAlex** — CC0.
- **Semantic Scholar** — used under the Semantic Scholar API License Agreement when an API key is configured.
