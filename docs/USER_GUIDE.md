# PLSQuawk User Guide

*PLSQuawk - The PL/SQL to English Translator*

This guide walks you through PLSQuawk, the PL/SQL to English Translator, from your first run to getting the most out of it. You don't need to read it all at once. Start with the first three sections, try a run, and come back to the rest when you need it.

**Contents**

1. [What the translator does](#1-what-the-translator-does)
2. [Setting it up](#2-setting-it-up)
3. [Your first run](#3-your-first-run)
4. [Choosing which files to read](#4-choosing-which-files-to-read)
5. [Reading the English](#5-reading-the-english)
6. [Teaching it your business names with a glossary](#6-teaching-it-your-business-names-with-a-glossary)
7. [How code is grouped](#7-how-code-is-grouped)
8. [Exploring the graph](#8-exploring-the-graph)
9. [The reports](#9-the-reports)
10. [Running again](#10-running-again)
11. [Saving your settings in a file](#11-saving-your-settings-in-a-file)
12. [When something looks wrong](#12-when-something-looks-wrong)
13. [Quick reference](#13-quick-reference)

---

## 1. What the translator does

Old PL/SQL code tends to hold a lot of business knowledge that nobody has written down anywhere else. Reading it takes time and a good knowledge of Oracle, and the people who wrote it have often moved on.

The translator reads your PL/SQL files and explains them in plain English. For every procedure, function, trigger, package and anonymous block it writes a short summary (what goes in and out, which tables are read and changed, what else is called, how errors are handled) followed by the logic, step by step, with line numbers so you can always check the English against the code.

Along the way it also:

- works out which tables each program reads and which it changes,
- sorts the programs into business areas, using a glossary you provide,
- builds a map of programs, tables and calls that you can load into the Neo4j graph database, and
- writes reports so you know exactly how much was translated and what still needs a human eye.

A few things it deliberately does **not** do. It never connects to a database, so it only knows what's in the files you give it. Converting code never sends anything over the internet; only creating a document with your own AI service does, and only after you have reviewed the request and agreed to send it. And it never guesses: if the code doesn't make the meaning clear, the English sticks to what the code says, and anything it can't translate is shown exactly as written.

## 2. Setting it up

You need **Python 3.11 or newer**. To check, open PowerShell and type `python --version`.

**The quick way:** double-click **`buildfile.bat`** in the translator's folder. It creates a private Python environment in `.venv`, installs the translator and its libraries there (downloading them from PyPI), and adds the **PLSQuawk** shortcut described below. Run it again at any time to repair or update the setup.

**By hand:** open PowerShell in the translator's folder, then create a private Python environment for it and install it there. This keeps it separate from anything else on your machine.

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install .
```

That's it. You now have a command called `plsql-translator`. Whenever you open a new PowerShell window, run `.venv\Scripts\activate` again before using it.

To check it works:

```powershell
plsql-translator --version
```

### A desktop shortcut (recommended)

For everyday use, add a shortcut to your Desktop and Start menu (`buildfile.bat` already does this). To add it by hand, run this once from the translator's folder:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_shortcut.ps1
```

Double-click **PLSQuawk** to open it in its own window. You don't need PowerShell after that. Everything is on its home screen: **Convert code**, **Convert a folder** and **Open results**. See [Using the translator in a window](#using-the-translator-in-a-window).

To close it, choose **Quit** at the bottom of the menu: the window closes and the program stops. If you close the window yourself instead, the program notices and stops about three minutes later (never while a folder is still being converted). The window uses its own private Edge or Chrome profile, so your normal browser windows are not affected. To remove the shortcuts, run the same command with `-Remove` at the end.

## 3. Your first run

Pick a folder with some PL/SQL in it and choose somewhere for the results to go. The results folder should be new or empty.

```powershell
plsql-translator translate C:\code\payroll --recursive --out C:\results\payroll
```

`--recursive` tells it to look inside sub-folders too. Without it, only the files directly inside the folder are read.

While it works, you'll see each file name go by. When it finishes, you'll get a one-line summary like this:

```text
units: 13 complete, 0 partial, 0 failed | files: 7 parsed, 0 partial, 0 failed, 3 skipped | 35.2s | reports in C:\results\payroll\reports
```

A **unit** is one program: a procedure, function, trigger, package member or anonymous block. **Complete** means every statement was translated. **Partial** means most of it was, but some parts are shown as written instead. **Failed** means the code couldn't be read at all, usually because of a syntax error or because it's wrapped (encrypted by Oracle). **Skipped** files had no PL/SQL in them, such as a README or a script that only creates tables.

Your results folder now looks like this:

```text
C:\results\payroll
├── english\      one page of English per source file
├── groups\       one file per business area
├── graph\        graph.cypher, the map for Neo4j
└── reports\      summary.md, coverage.json, issues.json, glossary_missing.xlsx
```

**Start with `reports\summary.md`.** It tells you how the run went and lists anything that needs attention. Then open a page in `english\` and see how it reads.

### What the finishing number means

If you run the translator from a script, the exit code tells you how it went:

| Code | Meaning |
| :-- | :-- |
| 0 | Everything was read and translated |
| 1 | It finished, but something couldn't be fully translated. Check the reports |
| 2 | It couldn't start: a bad option, no matching files, a broken glossary or settings file, or an output folder that isn't empty |
| 3 | Something unexpected went wrong inside the tool |

A code of 1 is normal for real-world code. It just means there's something in the reports worth a look.

## 4. Choosing which files to read

You can give the translator any mix of files, folders and patterns:

```powershell
plsql-translator translate payroll_pkg.pkb fixes\hotfix.sql C:\code\shared --out results
plsql-translator translate "C:\code\**\*.pkb" --out results
```

**File names and extensions don't matter.** The translator looks at what's inside each file, so `.sql`, `.pks`, `.pkb`, `.prc`, `.trg`, `.txt` and files with no extension at all are all read the same way. A file with no PL/SQL in it is skipped and listed in the reports with the reason.

To narrow things down inside a folder, use `--include` and `--exclude`. Both take patterns, can be repeated, and ignore upper and lower case:

```powershell
plsql-translator translate C:\code --recursive --include "*.pkb" --include "*.pks" --exclude "archive/**" --out results
```

If a file matches both, `--exclude` wins. There's one exception: a file you name directly on the command line is always read, even if an exclude pattern matches it, because naming it is taken as a clear sign that you want it.

The translator always leaves out hidden folders, version-control folders such as `.git`, and the output folder itself. It doesn't follow shortcuts or symbolic links.

### Checking before you run

Not sure which files will be picked up? Add `--dry-run`. The translator lists the files it would read and the ones it would leave out, then stops without reading or writing anything:

```powershell
plsql-translator translate C:\code --recursive --exclude "archive/**" --dry-run
```

### A few things it handles for you

- **SQL\*Plus lines** such as `SET`, `PROMPT`, `SPOOL`, `WHENEVER` and the `/` that ends a block are recognised and set aside rather than translated.
- **Script includes** (`@file.sql` and `@@file.sql`) aren't followed. Each one is noted in the reports so you can add that file yourself.
- **Substitution variables** like `&schema_name` are kept as they are, so the English shows exactly what the code shows.
- **Several programs in one file** are split apart and translated one by one. Table definitions and other plain SQL in the same file are skipped and listed.
- **Text that isn't code**, such as notes or pasted query results left in a script, is skipped and listed with its line numbers, without spoiling the code around it.
- **File encoding:** files are read as UTF-8. If that doesn't work, the translator falls back to Windows-1252 and tells you. If you know the encoding, you can set it with `--encoding`.

## 5. Reading the English

Each source file gets its own page in the `english` folder, with the same name plus `.md`. Inside, every program has two parts.

**The summary** comes first and gives you the shape of the program at a glance:

```text
- Inputs: p_inv_id (number)
- Reads: currency_exchange_rates (GL_DAILY_RATES_V)
- Writes: accounts_payable (XX_HHAS_689137)
- Calls: calc_tax (not found in the supplied files); Oracle built-ins: TRUNC
- Errors raised: error -20001 "Rate missing"
- Errors handled: NO_DATA_FOUND
- Status: complete, 0 translation gaps; one called program not found in the supplied files
```

If the code starts with a comment describing what it does, that comment appears as **Purpose**, in quotation marks. That's because it's the author's description, which the translator can't check.

**The steps** follow, numbered in the order the code runs, each with its line numbers:

```text
1. Find conversion_rate in currency_exchange_rates (GL_DAILY_RATES_V) where conversion_date
   equals today's date (time removed), and keep it in v_rate. (lines 4-6)
2. Update the records in accounts_payable (XX_HHAS_689137) where invoice_id equals p_inv_id: (lines 7-9)
   - set status to Paid ('P')
   - set amount_base to amount multiplied by v_rate
3. Call calc_tax with p_inv_id. (line 10)
```

After the steps come the exception handlers, and finally a list of anything that wasn't translated.

### Phrases worth knowing

- **"has no value" / "has a value"** is how the English says `IS NULL` and `IS NOT NULL`.
- **"not found in the supplied files"** means the program calls something whose code you didn't include. It might live elsewhere in the database, or in a file you haven't added yet. It doesn't mean it's missing from the database.
- **"Oracle built-ins"** are Oracle's own functions and packages, such as `TRUNC`, `NVL` or `DBMS_OUTPUT`.
- **Brackets in conditions** are kept exactly. "If a and (b or c)" means the same as the code; the translator never rearranges a condition in a way that could change its meaning.
- **Loops over a cursor** are described as "for each record in …", without the open-fetch-close bookkeeping.

### When something is shown as written

Some code is shown exactly as written instead of being translated. This happens with unusual SQL, a handful of rarer PL/SQL features, and any statement with a syntax error. Each case is marked **[PRESERVED SQL]** or **[UNTRANSLATED]** in the steps, with the reason, and listed again in the gaps section at the end. The program's status then says *partial*.

**SQL built at run time** (`EXECUTE IMMEDIATE`, `OPEN … FOR` a string, `DBMS_SQL`) can't be read in advance, because the statement only exists when the program runs. The English says so plainly, and the tables that SQL touches can't be included in the program's reads and writes.

## 6. Teaching it your business names with a glossary

Out of the box, the English uses the names in your code. That's fine for `employees`, but not much help for `XX_HHAS_689137`. A **glossary** lets you give tables, columns, status codes, exceptions and programs friendly names, and tells the translator which business area each table belongs to.

You can write a glossary as an Excel sheet or a JSON file, and pass it in with `--glossary`:

```powershell
plsql-translator translate C:\code --recursive --out results --glossary glossary.xlsx
```

### What goes in a glossary

Each row describes one name:

| Column | Do I need it? | What it's for |
| :-- | :-- | :-- |
| `source_token` | Always | The name as it appears in the code, like `XX_HHAS_689137` or `'P'` |
| `english_label` | Almost always | The friendly name to show, like `accounts_payable` |
| `category` | Always | One of `table`, `view`, `column`, `status_code`, `exception`, `program_unit` |
| `scope` | For status codes | Which table and column a code belongs to, like `XX_HHAS_689137.STATUS`. For a column, the table it belongs to (optional) |
| `domain` | Optional | The business area for grouping, like `accounts_payable`. Tables and views only |
| `first_occurrence_only` | Optional | Leave it blank or `true` to show the code name only the first time; `false` to show it every time |
| `ignore_in_grouping` | Optional | `true` for shared tables that shouldn't decide a group, like a currency-rates table |
| `notes` | Optional | Anything you want to remember; the translator ignores it |

In Excel, put the column names in the first row of the first sheet, in any order. Extra columns are ignored. In JSON, write a list of rows:

```json
[
  {"source_token": "XX_HHAS_689137", "english_label": "accounts_payable", "category": "table", "domain": "accounts_payable"},
  {"source_token": "GL_DAILY_RATES_V", "english_label": "currency_exchange_rates", "category": "view", "ignore_in_grouping": true},
  {"source_token": "P", "english_label": "Paid", "category": "status_code", "scope": "XX_HHAS_689137.STATUS"}
]
```

### How the labels appear

The first time a name comes up in a program, you see both: **accounts_payable (XX_HHAS_689137)**. After that, just **accounts_payable**. That way the English reads smoothly, but you can always find the real name in the code. The summary lists always show both forms. If you'd rather start fresh once per run instead of once per program, add `--first-occurrence run`.

A few rules keep the labels honest:

- Names are matched whole and without regard to case, so `XX_INV` matches `xx_inv` but never `XX_INVOICE`. Names written in double quotes in the code are matched exactly.
- A name with a schema, like `SALES.ORDERS`, wins over a plain `ORDERS` entry.
- Text inside comments and quoted strings is never changed.
- A status code like `'P'` is only labelled when it's compared with, or assigned to, the exact column in its `scope`. The same letter elsewhere in the code is left alone.
- Labels only change the English. Reports, group files and the graph always keep the real code names, so nothing gets lost or mixed up.

### The easy way to start a glossary

You don't need to write one from scratch. Every run creates **`reports\glossary_missing.xlsx`**, listing every table without a glossary entry, plus any names that look cryptic. By default, "cryptic" means starting with `XX`, the usual prefix for Oracle custom objects. You can choose your own pattern with `--cryptic-pattern`, for example `--cryptic-pattern "^(XX|ZZ)_"`.

The file has the glossary columns ready to fill in, plus a few helpful extras: how the name was written in the code, how many times it appears, and where you can find an example. Fill in the labels and categories, save it, and pass it back in with `--glossary`. The extra columns are ignored, and any rows you leave blank are simply skipped, with a note in the reports.

### Checking a glossary

Before a big run, check your glossary on its own:

```powershell
plsql-translator check-glossary glossary.xlsx team_overrides.json
```

It tells you how many rows were accepted, lists any rows with problems (a missing label, an unknown category, a duplicate), shows which entries a later file overrides, and lists the business areas and ignored tables it found. It finishes with code 0 if every row is fine, 1 if some rows would be skipped, and 2 if a file can't be read.

You can use several glossary files together. When two files describe the same name, **the later one wins**, which makes it easy to keep a shared glossary plus a small file of your own corrections. Within a single file, if the same name appears twice, the first row is used and you get a warning.

## 7. How code is grouped

Grouping sorts your programs into business areas, so you can see at a glance which code belongs to payroll, which to invoicing, and so on. It's driven entirely by the `domain` column in your glossary. Without a glossary, every program lands in one of the special groups below.

For each program, the translator looks at every table it uses and asks your glossary which area that table belongs to. **Changing a table counts 3 points** for its area. **Only reading it counts 1 point.** Each table counts once per program, and if a program both reads and changes a table, it counts as a change. The area with the most points wins.

When two areas tie, the one with more changed tables wins. If they're still level, the program goes into a **MIXED** group, and its file lists the areas that tied. The translator never breaks a tie by alphabet or by luck.

Some programs don't fit an area, and they get one of these groups instead:

| Group | Why a program ends up here |
| :-- | :-- |
| UNCLASSIFIED | It uses tables, but none of them has a business area in the glossary |
| SHARED_UTILITY | Every table it uses is marked `ignore_in_grouping` |
| NO_DATA_ACCESS | It doesn't touch any tables at all |
| MIXED | Two or more areas tied, as described above |
| UNPARSED | The code couldn't be read, so there's nothing to group on |

Programs inside a package are grouped one by one, so a single package can spread across several areas. The summary report shows that spread for each package. Programs don't inherit a group from the programs that call them.

### The group files

Each group gets a file in the `groups` folder, such as `grp_accounts_payable.json`. For every program in the group, the file includes:

- where it lives and its status,
- the tables it reads and changes, and what it calls,
- its English summary and steps,
- the score for each area, and
- a full explanation of the decision: which tables counted, how many points each was worth, which were ignored or had no area, and any tie.

If you ever wonder why a program landed where it did, the explanation in its group file will tell you.

One field worth knowing is **`dependencies_incomplete`**. When it's `true`, the program does something the translator can't see into, such as building SQL at run time, so its list of tables and calls may not be complete. Those programs are worth a manual look.

## 8. Exploring the graph

`graph\graph.cypher` is a script for **Neo4j**, a database built for exploring connections. Loaded into Neo4j, it lets you click through your code: which programs change a table, what a program calls, and which programs make up a business area.

The graph contains programs, tables, business-area groups, and **external units**. External units stand in for programs that are called but weren't in your files. Calls to Oracle's own built-ins are left out, so the graph shows only your business logic.

**In the window:** after a folder conversion, choose **Build Knowledge Graph** in the menu. It shows how many programs, tables and connections the graph holds and where the file is. It also has an **Open folder** button and the load commands below, filled in with your path and ready to copy. The window doesn't connect to Neo4j; you run the command yourself.

To load it, use Neo4j's `cypher-shell` tool. Neo4j Desktop includes it; open a terminal from your database in Neo4j Desktop to use it. If you load from your own PowerShell window instead, `cypher-shell.bat` is in the database's `bin` folder (for Neo4j Desktop, under `%USERPROFILE%\.Neo4jDesktop2\Cache\dbmss\`), and it needs Java: set `JAVA_HOME` to the runtime Neo4j Desktop keeps under `%USERPROFILE%\.Neo4jDesktop2\Cache\runtime\` if your own Java is older.

**On Windows, let PowerShell ask for the password.** Run with a file (`-f`), `cypher-shell` may not ask for the password; it then fails to sign in and loads nothing. This line asks for the password first, with the typing hidden, hands it to `cypher-shell` for this one load, shows the exit code and clears it again:

```powershell
$env:NEO4J_PASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR((Read-Host 'Neo4j password' -AsSecureString))); cypher-shell -a neo4j://127.0.0.1:7687 -u neo4j -d payroll -f 'C:\results\payroll\graph\graph.cypher'; "exit code: $LASTEXITCODE"; Remove-Item Env:NEO4J_PASSWORD
```

`exit code: 0` at the end means everything loaded. Replace `payroll` with the name of your database; the **Build Knowledge Graph** page fills in your file's path. A fresh, empty database works best, so your code map doesn't mix with other data. Where `cypher-shell` does ask for the password itself, the short form is enough:

```powershell
cypher-shell -a neo4j://127.0.0.1:7687 -u neo4j -d payroll -f C:\results\payroll\graph\graph.cypher
```

**Loading the same file again is safe.** The script only adds what isn't already there, so running it twice doesn't create duplicates. It also sets up the rules Neo4j needs to keep each program, table, group and external unit unique.

**Check that everything loaded.** Run this in Neo4j Browser (or Neo4j Query). It counts each kind of connection; the **Build Knowledge Graph** page shows the counts to expect.

```
MATCH ()-[r]->() RETURN type(r) AS connection, count(*) AS how_many ORDER BY connection
```

If it gives no rows at all, the load most likely never signed in: use the PowerShell line above, which asks for the password first. If it gives smaller counts, loading stopped part way. `cypher-shell` stops at the first statement that fails and shows the error; the nodes come first in the file, so a stopped load leaves nodes without connections. Load again and read the message.

**See the connections, not just the boxes.** Ask for paths, which include the connections, for example:

```
MATCH path = (:ProgramUnit)-[:WRITES]->(:Relation) RETURN path
```

A query that returns only nodes, such as `MATCH (n) RETURN n`, shows the boxes without the lines between them in current versions of Neo4j. Neo4j also opens on its default database: if you loaded the graph into another one, choose it in the **Database** menu first, or start the query with `USE` and its name, for example `USE testdb MATCH path = …`. The **Build Knowledge Graph** page has ready-to-copy queries for writes, reads, calls and everything at once.

**Business areas need a glossary.** Without a glossary that names each table's business area, most programs go into the **UNCLASSIFIED** group, so the groups in the graph say little. Add a glossary (section 6) and convert again to get one group per business area.

## 9. The reports

The `reports` folder tells you how the run went. Here's what each file is for.

**`summary.md`** is the place to start. It's a short page with the totals (files, programs and statements), the files that weren't fully read and why, the most common things that couldn't be translated, how calls were resolved, and how many programs ended up in each group.

**`coverage.json`** holds the same information in full detail, for every file and every program, in a form other tools can read. It also records the settings used for the run, so you can tell later exactly how a set of results was produced.

**`issues.json`** lists every problem and note, one by one. Each one has how serious it is, where in the code it happened (file and lines), what kind of thing it was, the reason, and the source text involved. Long snippets are cut down to 40 lines, but the full line range is always given.

**`glossary_missing.xlsx`** is the ready-to-fill glossary described in [section 6](#the-easy-way-to-start-a-glossary).

### Using the translator in a window

The desktop shortcut (see [section 2](#a-desktop-shortcut-recommended)) opens the translator in its own window, with three choices on the home screen.

**Convert code.** Paste one or more programs on the left and choose **Convert to English**. The right-hand side shows each program's inputs, its steps, what happens if an error occurs, and the tables it reads and changes. Each step shows the lines it came from; untick **Show line references** to hide them on screen. **Copy** puts the English on the clipboard with its formatting, ready to paste into Word or an e-mail. **Download** saves it as a plain text file (a Markdown version is linked below the results). When the program has just started, it spends about half a minute getting the converter ready in the background; a conversion started in that time waits for it, and the page says so. **Create an AI document** takes you straight to a design document for the pasted code. To use your business names, open **Business names** and choose your glossary files. The pasted code is analysed on your computer and kept in a temporary folder that's removed when the program stops.

**Convert a folder.** Choose the folder that holds the code (**Choose…** opens a normal Windows folder picker), optionally your glossary files, and where to save the results. If you leave that empty, it fills in a folder beside the code, for example `C:\code\payroll-results`. Then choose **Convert to English**. A progress bar shows each file. **Cancel** stops before the next file and writes nothing. When it finishes, the results open by themselves. It's the same as running `translate … --evidence`, so the results folder is just like the ones in [section 3](#3-your-first-run).

**Open results.** Look again at a results folder you made earlier.

Once results are open, the menu also shows the dashboard, groups, programs, issues, the selected scope and documents. These are described below.

You can also start it from PowerShell:

```text
plsql-translator ui C:\results\payroll
```

It prints a link and opens it in your web browser. Add `--app` to open it in its own window instead. From there you can see the totals, the groups, every program with its English steps and tables, and the issues. You can filter by group, status, file or search text. You can also tick programs or whole groups to build a "selected scope" for a document (see below).

A few things to know:

- **It only reads what is already in the folder.** Nothing is analysed again. If the run was made without `--evidence`, you'll see the summaries and steps but not the line-by-line detail.
- **It stays on your computer.** Only this computer can reach it, and nothing is sent anywhere. The link contains a one-time key, so other web pages can't use it. If you see "This page needs the link from the terminal", copy the full link that was printed.
- **Keep the window open while you use it.** Press Ctrl+C in that window to stop.
- **The program list can show one or two more programs than the dashboard.** Programs declared inside another program are listed separately and marked "inside …", but the totals count only top-level programs, as the reports do.

Leave out the folder (`plsql-translator ui`) to choose it on the first page instead.

### ✦ AI documents: creating a Technical Design Document

From **Selected scope**, choose **✦ Create an AI document from this scope**. This needs a results folder made with `--evidence`.

1. **Fill in the form.** The title, audience and purpose are required. Anything else you know about the system (its name, Oracle version, interfaces, known problems) is optional. It is passed on marked "typed by the user, not verified". You can also switch off the quoted SQL, the quoted text and messages, or the issue snippets. Each one you switch off is replaced by a note such as `[string_literal omitted: … line 8]`.
2. **Review the preview.** It shows exactly what would be sent, word for word: the instructions, the evidence and your context. It also shows the size, any secrets found, and what was left out. A password-like value (for example `IDENTIFIED BY …`) stops the request until you remove it. A token-like value is masked. A scope that is too large is refused, so choose fewer programs.
3. **Tick "I have reviewed what will be sent" and create the document.** If you change anything after the preview, you're asked to preview again.
4. **Watch it being written.** With your own AI, the window shows each step as it happens: **Sending to AI**, **AI connection successful**, **Awaiting AI response** (usually the longest step) and **Processing AI response**, with the time waited so far. If the service is busy it says it is trying again, and if the answer needs correcting it says it is asking the AI to correct it. The document opens by itself when it is ready.

This is the AI documents feature, marked ✦ in the menu and on its buttons. Each document is saved in its own folder, beside the results folder by default (for example `C:\results\payroll-documents\gen_…`). The folder holds `document.md`, `generation.json` (how it was made, with no code text), `response.json` and `payload.sha256`. You can choose another folder, but not one inside the results folder.

The document marks each section as analysis fact, user context, AI synthesis or not available. Each statement about the code ends with the program and line range it came from. The relation matrix, call matrix and traceability tables are built on your computer from the evidence, not by an AI. If a check fails, the document says so at the top, and any reference that could not be checked reads "(unverified reference)".

**Who writes it.** Under **Send to** you choose:

- **Your AI: <connection>**, for each connection that is set up in **AI settings** (below). The reviewed request is sent to that service, using that connection's key, and the answer is checked before it is saved.
- **Offline demo (no AI).** The document is built from the evidence on your computer, nothing is sent anywhere, and every section says it was not written by an AI.

**What to send.** Under the **Send to** list there are three choices. Each is chosen for one document only: a new document always starts with **🛡 Analysis only**, and any choice the program does not recognise also means Analysis only.

- **🛡 Analysis only** (the default). The analyser's English, the names of tables, columns and programs, and the context you typed. No source code.
- **⚠ Analysis + source code.** Also the source code of every chosen program. A warning appears as soon as you choose it, and again on the preview, the consent box reads "including source code" and the button reads "⚠ Send with source code". Give the folder the results were made from (filled in for you when this session made the results). Each program's lines are read from there and checked against the analysis; if a file has changed since it was analysed, or the folder is wrong, nothing is sent. You can remove comments, and string literals and messages, first. The line numbers stay the same.
- **✎ Improve a document.** Also a document for the AI to improve: the English translation of the chosen programs, or an earlier document (from this session or the documents folder), chosen each time. The document you choose is never changed; the improved version is saved as a new document.

The offline demo offers Analysis only. The preview always says at the top which choice it is, and so does each document (under "What was sent") and the **AI documents** page (🛡, ⚠ or ✎).

### AI settings: your own AI services

Choose **AI settings** in the menu. You can keep as many connections as you need, for example *Azure GPT*, *Azure Grok* and *Gemini*, each with its own format, endpoint, model and key. **+ Add a connection** adds one; **Edit** changes one. For each connection you give a name and four things from your provider:

1. **Request format.** *OpenAI-compatible* covers OpenAI, Azure OpenAI and Azure AI Foundry deployments (GPT, Grok and other models), Google Gemini, xAI, OpenRouter, company gateways and local servers such as LM Studio or Ollama. Choose *Anthropic Messages* for Anthropic's API. Services that sign in with cloud credentials instead of a key (Amazon Bedrock, Google Vertex AI) are not supported, unless your company offers an OpenAI-compatible gateway in front of them.
2. **Endpoint.** The base address. Examples:

   | Service | Format | Endpoint |
   | :-- | :-- | :-- |
   | OpenAI | OpenAI-compatible | `https://api.openai.com/v1` |
   | Azure OpenAI or Azure AI Foundry | OpenAI-compatible | `https://<your-resource>.openai.azure.com/openai/v1` |
   | Google Gemini | OpenAI-compatible | `https://generativelanguage.googleapis.com/v1beta/openai` |
   | xAI (Grok) | OpenAI-compatible | `https://api.x.ai/v1` |
   | Anthropic | Anthropic Messages | `https://api.anthropic.com` |

   It must start with `https://`. A model running on this computer may use `http://127.0.0.1` or `http://localhost` if you tick **Allow a local test server**.
3. **Model.** The model name your provider gives you; for Azure, the deployment name. The program never picks one for you and never switches to another.
   **Time limit (seconds).** The longest one document waits for this service, retries included: 180 seconds (three minutes) unless you change it, from 60 to 900. Large scopes and reasoning models may need 300 or more. When the time is up, the document page says so; try again later, choose fewer programs, or raise the limit. A large scope or a reasoning model may need more time.
4. **API key.** Paste it and choose **Save**. With **Remember on this computer** ticked, it is kept in Windows Credential Manager, encrypted under your Windows account, one entry per connection. Without it, the key is forgotten when you quit. The page then only says where the key is kept; it never shows the key again. **Remove the key** deletes it, and **Delete this connection** deletes the connection and its key. If no connection is saved, the `BYO_AI_BASE_URL`, `BYO_AI_MODEL`, `BYO_AI_PROVIDER` (`openai` or `anthropic`) and `BYO_AI_API_KEY` environment variables give one.

Each key is used only for its own connection's endpoint. Keys are never written to the results, documents, logs or the browser, and never part of what is sent as the request; a key only travels in the connection to its provider. The names, formats, endpoints and models are kept in `%LOCALAPPDATA%\plsql-translator\ai_settings.json`.

Your provider processes what you send under its own terms and data retention settings, which this program cannot control. Make sure you are allowed to send the material to it, including under any employer or client confidentiality terms, and above all before choosing **⚠ Analysis + source code**. If the provider refuses the key, the model name, or the size of the request, the document page says which, and nothing is retried that would need your action first.

## 10. Running again

The translator won't write into a folder that already has files in it, unless you add `--force`:

```powershell
plsql-translator translate C:\code --recursive --out C:\results\payroll --force
```

Even with `--force`, it's careful. It keeps a small list (`.plsql-translator-manifest.json`) of the files it created last time, and only replaces or removes those. Anything else in the folder, such as your own notes or an edited glossary, is never touched. If one of its outputs would overwrite a file it didn't create, it leaves that file alone and tells you.

Because the output is exactly the same every time for the same input and settings, you can safely keep results in version control and compare runs to see what changed in the code.

## 11. Saving your settings in a file

If you run the translator often with the same options, put them in a small JSON settings file and pass it with `--config`:

```json
{
  "out": "results/payroll",
  "recursive": true,
  "include": ["*.pks", "*.pkb", "*.sql"],
  "exclude": ["archive/**"],
  "glossary": ["glossary.xlsx", "my_corrections.json"],
  "first_occurrence": "unit",
  "cryptic_pattern": "^XX",
  "scoring_weights": {"write": 3, "read": 1},
  "snippet_max_lines": 40
}
```

```powershell
plsql-translator translate C:\code --config payroll_settings.json
```

Every setting is optional. Anything you type on the command line wins over the file, and a list you type, such as `--glossary`, replaces the file's list rather than adding to it. Paths in the file are relative to the file's own folder, so a project's settings can travel with it.

Two settings only exist here. **`scoring_weights`** changes how many points changing and reading a table are worth in grouping. **`snippet_max_lines`** changes how many lines of source are kept in report snippets.

`--force` and `--dry-run` can't go in a settings file. Overwriting results should always be a deliberate choice made at the moment you run.

If the file has a misspelled setting or a value that doesn't make sense, the translator stops before doing anything (exit code 2) and tells you exactly which setting is wrong.

## 12. When something looks wrong

**"output folder … is not empty"**
Choose a new folder, or add `--force` to replace the results of an earlier run. See [section 10](#10-running-again).

**"no input files matched"**
Check the path and any `--include` or `--exclude` patterns. Try `--dry-run` to see what's being picked up, and remember `--recursive` if your files are in sub-folders.

**A file is listed as skipped: "no PL/SQL found"**
The file had no procedures, functions, packages, triggers or blocks in it. It might hold only table definitions, notes or data. That's expected, and the file is still listed so you know it was looked at.

**A program failed with a syntax error**
The reports give the line and the reason. Most often there really is a mistake in the code, or the file is a work in progress. The rest of the file and all the other files are still translated. When only a single statement is broken, the translator usually keeps the rest of the program and shows that one statement as written.

**"wrapped source"**
The code was encrypted with Oracle's wrap utility, so there's nothing readable to translate. You'll need the original unwrapped source.

**Odd characters in the English**
The file was probably saved in an encoding other than UTF-8. Look for an encoding warning in `issues.json`, and try `--encoding cp1252` or whichever encoding the file uses.

**A call says "not found in the supplied files"**
The called program's code wasn't in the files you gave the translator. Add the file that contains it, and the call will be linked up on the next run.

**A program is in UNCLASSIFIED**
None of its tables has a `domain` in your glossary. Check `glossary_missing.xlsx` for the tables to add, then run again.

**The English for a statement looks wrong**
Compare it with the code using the line numbers shown. If the translation changes the meaning, please treat it as a bug and report it with a small example, written for the purpose rather than copied from real code.

## 13. Quick reference

```text
plsql-translator translate INPUT... --out FOLDER [options]
plsql-translator check-glossary FILE...
plsql-translator ui [RESULTS] [--port N] [--no-browser] [--app] [--idle-exit MINUTES]
plsql-translator --version
```

| Option | What it does |
| :-- | :-- |
| `--out FOLDER` | Where to write the results (required, here or in a settings file) |
| `--recursive` | Also read sub-folders |
| `--include PATTERN` | Only read files matching this pattern (repeatable) |
| `--exclude PATTERN` | Leave out files matching this pattern (repeatable; wins over `--include`) |
| `--dry-run` | List the files that would be read, then stop |
| `--glossary FILE` | Use a glossary, `.xlsx` or `.json` (repeatable; later files win) |
| `--first-occurrence unit\|run` | Show the code name with a label once per program (default) or once per run |
| `--cryptic-pattern PATTERN` | Which names to list in `glossary_missing.xlsx` (default `^XX`) |
| `--encoding NAME` | Read the files with this encoding instead of detecting it |
| `--config FILE` | Read default settings from a JSON file |
| `--force` | Replace the results of an earlier run in the same folder |
| `--evidence` | Also write `evidence/evidence.json`, a structured summary of every program used by the upcoming document-generation features. It only adds that one file; every other result stays exactly the same. It never sends anything anywhere |

Run `plsql-translator translate --help` at any time for the same list.
