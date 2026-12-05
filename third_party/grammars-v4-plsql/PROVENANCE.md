# Provenance: grammars-v4 PL/SQL grammar

- Source: https://github.com/antlr/grammars-v4, folder `sql/plsql`
- Pinned commit: see `SOURCE_COMMIT`
- Retrieved: 2026-12-04

| File | Licence evidence |
| :--- | :--- |
| `PlSqlLexer.g4`, `PlSqlParser.g4` | Apache License 2.0 header in each file (Porcelli 2009-2011, Kochurkin 2015-2019, Adams 2017-2018). Notices must be kept. |
| `Python3/PlSqlLexerBase.py`, `Python3/PlSqlParserBase.py` | **No licence header**, and the grammars-v4 repository has no root LICENSE file. Licence is undetermined. **Removed from the repository** (2026-12-04); replaced by our own `plsql_translator/parser/_base.py`, imported by the generated parser through shims written by `scripts/build_parser.py`. |
| `Python3/transformGrammar.py` | Removed; not used (it corrupts the `'\|\|'` token); replaced by `scripts/build_parser.py`. |

ANTLR 4.13.2 tool (`tools/antlr-4.13.2-complete.jar`, build time only) and `antlr4-python3-runtime` 4.13.2 (runtime, package metadata: BSD) are BSD-3-Clause.
jar SHA-256: eae2dfa119a64327444672aff63e9ec35a20180dc5b8090b7a6ab85125df4d76
