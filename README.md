# PLSQuawk - The PL/SQL to English Translator

Point PLSQuawk at a folder of PL/SQL code and it writes back plain English: what each procedure, function, trigger and package does, step by step, in words a person can follow.

It also works out which tables each piece of code reads and changes, sorts the code into business areas, and produces a knowledge graph you can load into Neo4j to see how everything connects.

Converting code happens entirely on your own computer. It never connects to your database, and nothing is sent anywhere unless you choose to create an AI document with your own AI service.

## What you get

- **English write-ups** of every program, one page per source file
- **Groups** that sort your code into business areas, such as bookings or invoicing
- **A knowledge graph** for Neo4j: which programs read and change which tables, and what calls what
- **Reports** that say exactly what was translated, what wasn't, and why
- **A window to explore it all**: convert pasted code or a whole folder, browse programs and groups, and copy ready-made Neo4j queries
- **AI documents, if you want them**: technical design documents written by your own AI service (OpenAI, Azure, Gemini, Anthropic and others) from the analysis, with your key kept in Windows Credential Manager

Here's a small taste. Given this procedure:

```sql
CREATE OR REPLACE PROCEDURE process_ap_invoice (p_inv_id IN NUMBER) IS
  v_rate NUMBER;
BEGIN
  SELECT conversion_rate INTO v_rate
    FROM gl_daily_rates_v
   WHERE conversion_date = TRUNC(SYSDATE);
  UPDATE xx_hhas_689137
     SET status = 'P', amount_base = amount * v_rate
   WHERE invoice_id = p_inv_id;
  calc_tax(p_inv_id);
...
```

you get something like this:

> 1. Find conversion_rate in currency_exchange_rates (GL_DAILY_RATES_V) where conversion_date equals today's date (time removed), and keep it in v_rate.
> 2. Update the records in accounts_payable (XX_HHAS_689137) where invoice_id equals p_inv_id:
>    - set status to Paid ('P')
>    - set amount_base to amount multiplied by v_rate
> 3. Call calc_tax with p_inv_id.

The friendly names, like "accounts_payable" for `XX_HHAS_689137`, come from a glossary you can write yourself in Excel. Without one, PLSQuawk simply uses the names in the code.

## Getting started (Windows)

You need **Python 3.11 or newer** from [python.org](https://www.python.org/downloads/).

1. Download this repository (**Code > Download ZIP**, then unzip it) or clone it:

   ```powershell
   git clone https://github.com/sajo-a/PLSQuawk.git
   ```

2. Double-click **`buildfile.bat`** in the folder. It creates a private Python environment, installs PLSQuawk and its libraries, and adds a **PLSQuawk** shortcut to your Desktop and Start menu.

3. Double-click **PLSQuawk**. Choose **Convert a folder**, pick your PL/SQL code and a results folder, and start.

Prefer the command line? After `buildfile.bat` has run:

```powershell
.venv\Scripts\plsql-translator translate C:\path\to\your\code --recursive --out C:\path\to\results
```

Open `C:\path\to\results\reports\summary.md` first. It tells you how the run went and where to look next.

## Learn more

The [user guide](docs/USER_GUIDE.md) walks through everything in plain language: choosing files, reading the English, writing a glossary, understanding the groups, loading the knowledge graph into Neo4j, creating AI documents and fixing common problems.

## A few promises PLSQuawk keeps

- **It doesn't guess.** If the code doesn't say what something means, the English won't pretend to know. Anything it can't translate is shown exactly as written, with the line numbers, and listed in the reports.
- **It doesn't lose anything.** Every statement in your code is either translated, shown as written, or reported. Nothing is quietly dropped.
- **It's repeatable.** Run it twice on the same files with the same settings and you get exactly the same output, byte for byte.
- **Your code stays yours.** Converting needs no internet and no database connection. An AI document is sent only to the service you set up, only after you have seen exactly what will be sent and agreed, and by default it contains the analysis, never your source code.

## Licence

PLSQuawk is released under the [MIT licence](LICENSE). It reads PL/SQL using the open-source grammars-v4 PL/SQL grammar (Apache License 2.0) and depends on a few Python libraries; their licences are listed in [docs/THIRD_PARTY.md](docs/THIRD_PARTY.md).
