# Third-party components

| Component | Version | Use | Licence | Evidence |
| :--- | :--- | :--- | :--- | :--- |
| grammars-v4 PL/SQL grammar | pinned commit | parser grammar (generated code in `plsql_translator/parser/_generated`) | Apache-2.0 | header in each `.g4`; licence text in `third_party/grammars-v4-plsql/LICENSE-Apache-2.0.txt`; see `PROVENANCE.md` there |
| ANTLR tool | 4.13.2 | build time only (regenerate parser) | BSD-3-Clause | jar SHA-256 in PROVENANCE.md |
| antlr4-python3-runtime | 4.13.2 | runtime | BSD-3-Clause | package metadata |
| openpyxl | 3.1.5 | runtime: `.xlsx` glossary, `glossary_missing.xlsx` | MIT | `LICENCE.rst` in the wheel |
| et-xmlfile | 2.0.0 | runtime (openpyxl dependency) | MIT; includes Python standard-library code under the PSF licence | `LICENCE.rst`, `LICENCE.python` in the wheel |
| Flask | 3.1.3 | runtime: local GUI (`plsql-translator ui`) | BSD-3-Clause | `LICENSE.txt` in the wheel; package metadata |
| Werkzeug | 3.1.9 | runtime (Flask dependency): local web server | BSD-3-Clause. Its debugger's Silk icons are CC-BY-2.5/3.0; the debugger is **never enabled** (it can run code), so they are not used | `LICENSE.txt`, `debug/shared/ICON_LICENSE.md` |
| Jinja2 | 3.1.6 | runtime (Flask dependency): HTML templates | BSD-3-Clause | `LICENSE.txt` in the wheel |
| MarkupSafe | 3.0.4 | runtime (Jinja2 dependency): HTML escaping | BSD-3-Clause | `LICENSE.txt` in the wheel |
| itsdangerous | 2.2.0 | runtime (Flask dependency) | BSD-3-Clause | `LICENSE.txt` in the wheel |
| click | 8.5.1 | runtime (Flask dependency) | BSD-3-Clause | `LICENSE.txt` in the wheel |
| blinker | 1.9.0 | runtime (Flask dependency) | MIT | `LICENSE.txt` in the wheel |
| colorama | 0.4.6 | Windows console colours (click dependency) | BSD-3-Clause | `LICENSE.txt` in the wheel |
