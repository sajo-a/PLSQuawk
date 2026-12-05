"""Results explorer: a local, server-rendered Flask app.

Security boundary (C8)
  * Listens on 127.0.0.1 only (serve() refuses any other host).
  * A random session token is created at launch and handed to the browser once in
    the launch URL; it is then kept in an HttpOnly, SameSite=Strict cookie. Every
    request must carry it, and the Host header must be the loopback address and
    port, which blocks other local pages and DNS-rebinding tricks.
  * Every POST also needs a matching hidden form token and, when the browser sends
    one, an Origin equal to this server.
  * No endpoint reads an arbitrary file: a results folder is opened only through
    results_service.load_run, which reads fixed file names inside it.
  * No outbound network, no debugger (it can run code), no external scripts or fonts.

The app holds one user's state in memory: the open run, the selected scope and the
folders opened in this session. It writes only where the user asks (a results folder,
a documents folder) and, for pasted code, to a private temporary folder that is
removed when the GUI stops.

JavaScript: one local file (static/app.js) for Copy, the "please wait" panel and a
15-second "still open" signal; every page works without it. No script is ever loaded
from elsewhere (script-src 'self').

Lifecycle: with --app the page opens in its own Edge or Chrome window with a
private profile, so Quit can close that window; the "still open" signal lets
--idle-exit stop the program soon after the window is closed. The parser is warmed up
in the background at start.
"""

from __future__ import annotations

import atexit
import hmac
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode

from flask import Flask, Response, abort, make_response, redirect, render_template, request, send_file, url_for

from .. import __version__
from ..ai import credentials as cred
from ..ai.excerpts import ExcerptOptions
from ..ai.provider import STAGES
from ..ai.http_provider import HttpProvider, SettingsError, check_settings, host_of
from ..ai.payload import SWITCH_KINDS, UserContext
from ..application import convert_service as cs
from ..application import generation_service as gs
from ..application import results_service as rs

COOKIE = "plsql_translator_session"


class SendJob:
    """One AI document being written in the background, so the window can show each stage as it happens."""
    STEPS = ("sending", "connected", "waiting", "processing")

    def __init__(self, label: str, sends_data: bool):
        self.label, self.sends_data = label, sends_data
        self.stage = "sending"
        self.done: set[str] = set()
        self.started = time.monotonic()
        self.finished = False
        self.error: str | None = None
        self.generation_id: str | None = None
        self.folder: Path | None = None
        self.thread: threading.Thread | None = None

    def reached(self, stage: str) -> None:
        if stage in ("sending", "retrying", "repair"):
            self.done = set()                       # a new attempt starts the steps again
        if stage in self.STEPS:
            self.done |= set(self.STEPS[:self.STEPS.index(stage)])
        self.stage = stage

    @property
    def waited(self) -> str:
        s = int(time.monotonic() - self.started)
        return f"{s // 60}:{s % 60:02d}"


@dataclass
class UiState:
    run: rs.RunView | None = None
    scope: set[str] = field(default_factory=set)
    recent: list[str] = field(default_factory=list)
    message: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    pending: dict | None = None                                  # the previewed request awaiting consent
    documents: dict[str, Path] = field(default_factory=dict)     # generation id -> folder (this session)
    form: dict = field(default_factory=dict)                     # last generate-form values, to refill it
    notice: str | None = None                                    # one-time message shown on the next page
    workdir: Path | None = None                                  # private temp folder for pasted code
    pastes: int = 0
    snippet: rs.RunView | None = None                            # the last pasted-code result
    snippet_code: str = ""
    snippet_glossary: str = ""
    job: cs.FolderJob | None = None                              # the folder analysis, if one was started
    analyse_form: dict = field(default_factory=dict)
    picker_lock: threading.Lock = field(default_factory=threading.Lock)
    sending: SendJob | None = None                               # the AI document being written


def tk_pick(kind: str, title: str, initial: str | None) -> list[str]:
    """A native Windows folder/file chooser, shown on this computer (tkinter is part of Python)."""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        start = initial if initial and Path(initial).is_dir() else None
        if kind == "folder":
            chosen = filedialog.askdirectory(parent=root, title=title, initialdir=start, mustexist=False)
            return [str(Path(chosen))] if chosen else []
        chosen = filedialog.askopenfilenames(parent=root, title=title, initialdir=start,
                                             filetypes=[("Glossary", "*.json *.xlsx"), ("All files", "*.*")])
        return [str(Path(c)) for c in chosen]
    finally:
        root.destroy()


def unit_title(u: dict) -> str:
    """'Procedure: process_bonus', 'Package body procedure: pkg.p', 'Anonymous block (lines 1-273)'."""
    if str(u.get("unit_type", "")).lower() == "anonymous_block":
        return f"Anonymous block (lines {u['line_start']}–{u['line_end']})"
    kind = str(u.get("unit_type", "")).replace("_", " ").capitalize()
    name = (f"{u['package']}." if u.get("package") else "") + str(u.get("name", ""))
    return f"{kind}: {name.lower()}"


def plain_text(markdown: str) -> str:
    """The English without Markdown marks, for pasting into Word, mail or a ticket."""
    import re

    out = []
    for line in markdown.splitlines():
        line = re.sub(r"^#+\s*", "", line)
        line = line.replace("**", "")
        line = re.sub(r"\*\((lines? [^)]*)\)\*", r"(\1)", line)
        out.append(line)
    return "\n".join(out).strip() + "\n"


def english_lines(text: str) -> list[tuple[int, str]]:
    """Split a rendered step into (depth, text) lines: '   - x' is depth 1, '     - x' depth 2."""
    out = []
    for line in (text or "").split("\n"):
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if stripped.startswith("- ") and indent:
            out.append(((indent - 1) // 2, stripped[2:]))
        else:
            out.append((0, line))
    return out


def create_app(token: str, allowed_hosts: list[str], initial_run: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(TOKEN=token, COOKIE=COOKIE, ALLOWED_HOSTS=set(allowed_hosts), MAX_CONTENT_LENGTH=4 * 1024 * 1024,
                      PICKER=tk_pick, OPENER=open_folder, KEYS=cred.KeyStore(), SHUTDOWN=None, LAST_SEEN=time.monotonic(), READY=threading.Event())
    app.config["READY"].set()            # serve() clears it while the parser warms up
    state = UiState()
    app.extensions["plsql_state"] = state
    app.jinja_env.filters["english_lines"] = english_lines
    app.jinja_env.filters["unit_title"] = unit_title
    if initial_run:
        _open(state, initial_run)

    # -------------------------------------------------------------- security

    @app.before_request
    def guard():
        if request.host not in app.config["ALLOWED_HOSTS"]:
            abort(403)
        app.config["LAST_SEEN"] = time.monotonic()
        if request.args.get("token") is not None:
            if not hmac.compare_digest(request.args["token"], token):
                abort(403)
            resp = redirect(request.path)
            resp.set_cookie(app.config["COOKIE"], token, httponly=True, samesite="Strict", path="/")
            return resp
        if not hmac.compare_digest(request.cookies.get(app.config["COOKIE"], ""), token):
            return make_response(render_template("locked.html"), 403)
        if request.method == "POST":
            origin = request.headers.get("Origin")
            if origin is not None and origin not in {f"http://{h}" for h in app.config["ALLOWED_HOSTS"]}:
                abort(403)
            if not hmac.compare_digest(request.form.get("csrf", ""), token):
                abort(403)
        return None

    @app.after_request
    def headers(resp):
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; style-src 'self'; img-src 'self'; "
                                                   "script-src 'self'; frame-ancestors 'none'; form-action 'self'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        # same-origin, not no-referrer: with no-referrer Chromium sends "Origin: null" on form posts,
        # which the Origin check (rightly) refuses. Nothing here links to another site anyway.
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.context_processor
    def common():
        notice, state.notice = state.notice, None
        return {"csrf": token, "state": state, "version": __version__, "notice": notice,
                "endpoint": request.endpoint}

    def need_run():
        if state.run is None:
            return redirect(url_for("home"))
        return None

    # -------------------------------------------------------------- pages

    @app.get("/")
    def home():
        return render_template("home.html")

    @app.get("/alive")
    def alive():
        """The page's "still open" signal; the guard has already recorded the time."""
        return ("", 204)

    @app.get("/help")
    def help_page():
        return render_template("help.html")

    @app.get("/open")
    def open_page():
        message, state.message = state.message, None
        return render_template("open.html", message=message)

    @app.post("/open")
    def open_run():
        folder = request.form.get("folder", "").strip().strip('"')
        if request.form.get("browse"):
            picked = pick("folder", "Choose a results folder")
            if picked is None:
                return redirect(url_for("open_page"))
            folder = picked[0] if picked else ""
            if not folder:
                return redirect(url_for("open_page"))
        if not folder:
            state.message = "Type or paste the path of a results folder."
            return redirect(url_for("open_page"))
        if not _open(state, folder):
            return redirect(url_for("open_page"))
        return redirect(url_for("dashboard"))

    def pick(kind: str, title: str, initial: str | None = None) -> list[str] | None:
        """None when no chooser can be shown (a message is set); [] when the user cancelled."""
        if not state.picker_lock.acquire(blocking=False):
            state.message = "A folder chooser is already open; look for it behind this window."
            return None
        try:
            return app.config["PICKER"](kind, title, initial)
        except Exception:  # noqa: BLE001 - no desktop, or tkinter missing
            state.message = "The folder chooser is not available here; type or paste the full path instead."
            return None
        finally:
            state.picker_lock.release()

    # -------------------------------------------------------------- convert pasted code

    def workdir() -> Path:
        if state.workdir is None:
            state.workdir = Path(tempfile.mkdtemp(prefix="plsql-translator-"))
            atexit.register(shutil.rmtree, state.workdir, True)
        return state.workdir

    @app.get("/convert")
    def convert():
        message, state.message = state.message, None
        units = []
        if state.snippet is not None:
            units = [{"unit": u, "card": rs.unit_card(state.snippet, u), "evidence": state.snippet.evidence.get(uid)}
                     for uid, u in state.snippet.units.items()]
            units.sort(key=lambda d: (d["unit"]["line_start"], d["unit"]["unit_id"]))
        markdown = cs.english_markdown(state.snippet) if state.snippet is not None else ""
        return render_template("convert.html", message=message, units=units, plain=plain_text(markdown),
                               code=state.snippet_code, glossary=state.snippet_glossary,
                               ready=app.config["READY"].is_set())

    @app.post("/convert")
    def convert_run():
        code = request.form.get("code", "")
        glossary = request.form.get("glossary", "")
        state.snippet_code, state.snippet_glossary = code, glossary
        if request.form.get("action") == "clear":
            state.snippet, state.snippet_code = None, ""
            return redirect(url_for("convert"))
        if request.form.get("action") == "browse_glossary":
            picked = pick("files", "Choose glossary files")
            if picked:
                state.snippet_glossary = "\n".join(cs.parse_paths(glossary) + picked)
            return redirect(url_for("convert"))
        app.config["READY"].wait(600)      # the background warm-up shares the parser
        state.pastes += 1
        try:
            run = cs.convert_text(code, cs.parse_paths(glossary), workdir() / f"paste-{state.pastes}")
        except (cs.ConvertError, rs.RunLoadError) as exc:
            state.message = str(exc)
            state.snippet = None
            return redirect(url_for("convert"))
        state.snippet = run
        n = len(run.units)
        state.notice = f"Done: {n} program{'' if n == 1 else 's'} converted. The English is ready."
        return redirect(url_for("convert", converted=1))

    @app.get("/convert/download")
    def convert_download():
        if state.snippet is None:
            abort(404)
        if request.args.get("format") == "md":
            return Response(cs.english_markdown(state.snippet), mimetype="text/markdown",
                            headers={"Content-Disposition": "attachment; filename=pasted_code_english.md"})
        return Response(plain_text(cs.english_markdown(state.snippet)), mimetype="text/plain; charset=utf-8",
                        headers={"Content-Disposition": "attachment; filename=pasted_code_english.txt"})

    @app.post("/convert/explore")
    def convert_explore():
        if state.snippet is None:
            return redirect(url_for("convert"))
        if not _open(state, str(state.snippet.out_dir)):
            return redirect(url_for("convert"))
        with state.lock:
            state.scope = set(rs.resolve_scope(state.run, project=True))
        state.notice = ("The pasted code is now open as results, with all of it selected. The menu on the left "
                        "shows its programs, groups and issues.")
        return redirect(url_for("generate"))

    # -------------------------------------------------------------- convert a folder

    @app.get("/analyse")
    def analyse():
        message, state.message = state.message, None
        values = state.analyse_form or {"recursive": "on"}
        return render_template("analyse.html", message=message, values=values, job=state.job)

    @app.post("/analyse")
    def analyse_post():
        f = {k: request.form.get(k, "").strip().strip('"') for k in ("source", "out")}
        f["glossary"] = request.form.get("glossary", "")
        for k in ("recursive", "force"):
            if request.form.get(k) == "on":
                f[k] = "on"
        action = request.form.get("action", "run")
        if action == "browse_source":
            picked = pick("folder", "Choose the folder that holds the code", f["source"] or None)
            if picked:
                f["source"] = picked[0]
                if not f["out"]:
                    f["out"] = cs.default_results_dir(picked[0])
        elif action == "browse_out":
            picked = pick("folder", "Choose where to save the results", f["out"] or f["source"] or None)
            if picked:
                f["out"] = picked[0]
        elif action == "browse_glossary":
            picked = pick("files", "Choose glossary files")
            if picked:
                f["glossary"] = "\n".join(cs.parse_paths(f["glossary"]) + picked)
        state.analyse_form = f
        if action != "run":
            return redirect(url_for("analyse"))
        if state.job is not None and not state.job.finished:
            return redirect(url_for("analyse_progress"))
        if f["source"] and not f["out"]:
            f["out"] = cs.default_results_dir(f["source"])
        app.config["READY"].wait(600)      # the background warm-up shares the parser
        job = cs.FolderJob(f["source"], f["out"], cs.parse_paths(f["glossary"]), recursive=f.get("recursive") == "on",
                           force=f.get("force") == "on")
        try:
            state.job = cs.start_folder_job(job)
        except cs.ConvertError as exc:
            state.message = str(exc)
            return redirect(url_for("analyse"))
        return redirect(url_for("analyse_progress"))

    @app.get("/analyse/progress")
    def analyse_progress():
        job = state.job
        if job is None:
            return redirect(url_for("analyse"))
        if job.state == "done" and request.args.get("stay") is None:
            if _open(state, job.out):
                state.notice = f"Finished. {job.message} Results saved in {job.out}."
                return redirect(url_for("dashboard"))
        return render_template("progress.html", job=job)

    @app.post("/analyse/cancel")
    def analyse_cancel():
        if state.job is not None:
            state.job.cancel.set()
        return redirect(url_for("analyse_progress"))

    # -------------------------------------------------------------- quit

    @app.post("/quit")
    def quit_app():
        stop = app.config.get("SHUTDOWN")
        if stop is not None:
            threading.Timer(0.5, stop).start()
        return render_template("bye.html")

    # -------------------------------------------------------------- your AI connections

    def own_provider(profile_id: str) -> HttpProvider:
        """The provider of one saved connection and its own key; SettingsError says what is missing."""
        s = cred.find_profile(profile_id)
        if s is None:
            raise SettingsError("that AI connection no longer exists; choose another")
        if not s.configured():
            raise SettingsError(f"set the endpoint and the model of {s.name} in AI settings first")
        key = app.config["KEYS"].get(s.id)
        if not key:
            raise SettingsError(f"add the API key for {s.name} in AI settings first")
        return HttpProvider(s, key)

    def connections() -> list[dict]:
        rows = []
        for s in cred.load_profiles():
            row = {"id": s.id, "name": s.name, "style": cred.STYLES.get(s.style, s.style), "model": s.model,
                   "host": "", "key": app.config["KEYS"].source(s.id), "problem": None}
            try:
                check_settings(s)
                row["host"] = host_of(s)
                if not row["key"]:
                    row["problem"] = "no API key yet"
            except SettingsError as exc:
                row["problem"] = str(exc)
            rows.append(row)
        return rows

    @app.get("/settings/ai")
    def ai_settings():
        profiles = cred.load_profiles()
        edit = request.args.get("edit", "")
        s = next((p for p in profiles if p.id == edit), None)
        if s is None and (edit == "new" or not profiles):
            s = cred.AiSettings(id="", name="" if profiles else "My AI")
        message, state.message = state.message, None
        return render_template("ai_settings.html", rows=connections(), s=s, styles=cred.STYLES,
                               defaults=cred.DEFAULT_ENDPOINTS, key_source=app.config["KEYS"].source(s.id) if s and s.id else None,
                               message=message, vault=app.config["KEYS"].vault.available())

    @app.post("/settings/ai")
    def ai_settings_post():
        keys = app.config["KEYS"]
        action = request.form.get("action", "save")
        pid = request.form.get("profile_id", "")
        profiles = cred.load_profiles()
        existing = next((p for p in profiles if p.id == pid), None)
        if action in ("delete_key", "delete_profile"):
            if existing is None:
                state.message = "That connection no longer exists."
                return redirect(url_for("ai_settings"))
            keys.delete(pid)
            if action == "delete_key":
                state.notice = f"The API key of {existing.name} was removed."
                return redirect(url_for("ai_settings", edit=pid))
            cred.save_profiles([p for p in profiles if p.id != pid])
            state.notice = f"The connection {existing.name} and its key were removed."
            return redirect(url_for("ai_settings"))
        name = " ".join(request.form.get("name", "").split())[:60]
        s = cred.AiSettings(style=request.form.get("style", "openai"),
                            endpoint=request.form.get("endpoint", "").strip(),
                            model=request.form.get("model", "").strip(),
                            allow_local_http=request.form.get("allow_local_http") == "on",
                            id=pid if existing is not None and pid != cred.ENV_ID else "", name=name,
                            time_limit_s=_whole_number(request.form.get("time_limit_s", "180")))
        back = url_for("ai_settings", edit=pid or "new")
        if not name:
            state.message = "Not saved: give the connection a name."
            return redirect(back)
        if any(p.name.lower() == name.lower() and p.id != pid for p in profiles):
            state.message = f"Not saved: another connection is already called {name}."
            return redirect(back)
        try:
            check_settings(s)
        except SettingsError as exc:
            state.message = f"Not saved: {exc}."
            return redirect(back)
        if not s.id:
            s.id = cred.new_profile_id(name, {p.id for p in profiles})
            profiles.append(s)
        else:
            profiles = [s if p.id == s.id else p for p in profiles]
        cred.save_profiles(profiles)
        key = request.form.get("api_key", "")
        notice = f"{name} saved."
        if key.strip():
            try:
                where = keys.set(s.id, key, remember=request.form.get("remember") == "on")
            except (ValueError, OSError) as exc:
                state.message = f"{name} saved, but the key was not: {exc}."
                return redirect(url_for("ai_settings", edit=s.id))
            notice += (" The key is saved in Windows Credential Manager." if where == "saved"
                       else " The key is kept for this session only.")
        state.notice = notice
        return redirect(url_for("ai_settings"))

    @app.get("/graph")
    def graph():
        if (r := need_run()) is not None:
            return r
        g = rs.graph_summary(state.run)
        temporary = state.workdir is not None and _inside(state.run.out_dir, state.workdir)
        command = rs.neo4j_command(g["path"]) if g else ""
        ps_command = rs.neo4j_powershell_command(g["path"]) if g else ""
        return render_template("graph.html", g=g, command=command, ps_command=ps_command, temporary=temporary,
                               check_query=rs.CHECK_QUERY, view_queries=rs.VIEW_QUERIES)

    @app.post("/graph/open")
    def graph_open():
        if (r := need_run()) is not None:
            return r
        g = rs.graph_summary(state.run)
        if g is None or not app.config["OPENER"](g["folder"]):
            state.notice = "Could not open the folder. Its location is shown below."
        return redirect(url_for("graph"))

    @app.get("/dashboard")
    def dashboard():
        return need_run() or render_template("dashboard.html", d=rs.dashboard(state.run))

    @app.get("/groups")
    def groups():
        return need_run() or render_template("groups.html", groups=rs.list_groups(state.run))

    @app.get("/units")
    def units():
        if (r := need_run()) is not None:
            return r
        f = rs.UnitFilter(group=request.args.get("group") or None, status=request.args.get("status") or None,
                          file=request.args.get("file") or None, text=request.args.get("q") or None,
                          has_issues=request.args.get("issues") == "1",
                          incomplete=request.args.get("incomplete") == "1",
                          issue_construct=request.args.get("construct") or None)
        cards = rs.list_units(state.run, f)
        return render_template("units.html", cards=cards, nested=rs.nested_count(cards), f=f, files=rs.files(state.run),
                               group_ids=list(state.run.groups), back=request.full_path)

    @app.get("/unit")
    def unit():
        if (r := need_run()) is not None:
            return r
        detail = rs.get_unit_detail(state.run, request.args.get("id", ""))
        if detail is None:
            abort(404)
        return render_template("unit.html", d=detail, back=request.full_path)

    @app.get("/issues")
    def issues():
        if (r := need_run()) is not None:
            return r
        a = request.args
        found = rs.list_issues(state.run, a.get("severity") or None, a.get("stage") or None,
                               a.get("construct") or None, a.get("file") or None)
        values = {k: sorted({str(i.get(k)) for i in state.run.issues if i.get(k)}) for k in ("severity", "stage",
                                                                                             "construct")}
        return render_template("issues.html", issues=found, values=values, args=a, files=rs.files(state.run))

    # -------------------------------------------------------------- scope

    @app.get("/scope")
    def scope():
        if (r := need_run()) is not None:
            return r
        cards = [rs.unit_card(state.run, state.run.units[u]) for u in sorted(state.scope)]
        return render_template("scope.html", cards=cards)

    @app.post("/scope/change")
    def scope_change():
        if (r := need_run()) is not None:
            return r
        action = request.form.get("action")
        try:
            with state.lock:
                if action == "add_units":
                    state.scope.update(rs.resolve_scope(state.run, unit_ids=request.form.getlist("unit_id")))
                elif action == "add_group":
                    state.scope.update(rs.resolve_scope(state.run, group_ids=request.form.getlist("group_id")))
                elif action == "project":
                    state.scope = set(rs.resolve_scope(state.run, project=True))
                elif action == "remove":
                    state.scope.difference_update(request.form.getlist("unit_id"))
                elif action == "clear":
                    state.scope.clear()
                else:
                    abort(400)
        except KeyError:
            abort(400)
        back = request.form.get("back", "")
        return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("scope"))

    # -------------------------------------------------------------- documents

    def scope_shape() -> tuple[str, list[str]]:
        """project when everything is selected; group when the selection is exactly whole groups."""
        run, chosen = state.run, set(state.scope)
        if chosen == set(run.units):
            return "project", []
        whole = [g for g, doc in run.groups.items() if {u["unit_id"] for u in doc["units"]} <= chosen]
        if whole and {u["unit_id"] for g in whole for u in run.groups[g]["units"]} == chosen:
            return "group", sorted(whole)
        return "units", []

    def form_inputs(form) -> tuple[gs.GenerationInputs, str, str]:
        tdef = gs.templates.load("technical_design_document", "1.0").definition
        fields = {f["id"]: form.get(f"field_{f['id']}", "").strip() for f in tdef["optional_fields"]}
        uc = UserContext(document_title=form.get("document_title", "").strip(),
                         audience=form.get("audience", "").strip(), purpose=form.get("purpose", "").strip(),
                         detail_level=form.get("detail_level", "detailed"),
                         terminology=form.get("terminology", "both"), fields=fields,
                         notes=form.get("notes", "").strip(),
                         additional_instructions=form.get("additional_instructions", "").strip())
        scope_type, group_ids = scope_shape()
        mode = gs.send_mode_of(form.get("send_mode"))
        excerpt, existing = None, None
        if mode == "code":
            excerpt = ExcerptOptions(form.get("source_dir", "").strip(), strip_comments=form.get("strip_comments") == "on",
                                     strip_strings=form.get("strip_strings") == "on")
        elif mode == "improve":
            choice = form.get("improve_source", "english")
            if choice.startswith("doc:"):
                folder = document_folders().get(choice[4:])
                if folder is None:
                    raise gs.GenerationError("choose the earlier document to improve")
                existing = gs.design_document(folder)
            else:
                existing = gs.english_document(state.run, sorted(state.scope))
        inputs = gs.GenerationInputs(sorted(state.scope), scope_type, group_ids, uc,
                                     {k: form.get(f"switch_{k}") == "on" for k in SWITCH_KINDS},
                                     send_mode=mode, excerpt_options=excerpt, existing_document=existing)
        return inputs, form.get("documents_dir", "").strip(), form.get("provider", "fake")

    def provider_for(provider_id: str):
        if provider_id.startswith("byo:"):
            return own_provider(provider_id[4:])
        if provider_id in gs.providers():
            return gs.providers()[provider_id]()
        raise gs.GenerationError("choose where to send the request")

    def source_default() -> str:
        """The folder the open results were made from, when this session knows it."""
        run = state.run
        if state.workdir is not None and run.out_dir.is_relative_to(state.workdir):
            return str(state.workdir / "src")
        job = state.job
        if job is not None and job.out and Path(job.out).resolve() == run.out_dir.resolve():
            src = Path(job.source)
            return str(src if src.is_dir() else src.parent)
        return ""

    def document_folders() -> dict[str, Path]:
        """Earlier documents that can be improved: this session's, and those in the documents folder."""
        found = {gid: f for gid, f in state.documents.items() if (f / "document.md").is_file()}
        roots = {documents_default(), (state.form.get("documents_dir") or "").strip()}
        for root in filter(None, roots):
            base = Path(root)
            if base.is_absolute() and base.is_dir():
                for f in sorted(base.glob("gen_*")):
                    if (f / "document.md").is_file() and (f / "generation.json").is_file():
                        found.setdefault(f.name, f)
        return found

    def document_title(folder: Path) -> str:
        try:
            with (folder / "document.md").open(encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("# "):
                        return line[2:].strip()[:80]
        except OSError:
            pass
        return folder.name

    @app.get("/generate")
    def generate():
        if (r := need_run()) is not None:
            return r
        if not state.scope:
            state.message = None
            return redirect(url_for("scope"))
        tdef = gs.templates.load("technical_design_document", "1.0").definition
        values = dict(state.form) or {"documents_dir": documents_default(),
                                      "detail_level": "detailed", "terminology": "both",
                                      **{f"switch_{k}": "on" for k in SWITCH_KINDS}}
        values.setdefault("source_dir", source_default())
        values["send_mode"] = gs.send_mode_of(values.get("send_mode"))
        message, state.message = state.message, None
        own = []
        for row in connections():
            if not row["problem"]:
                own.append({"value": f"byo:{row['id']}", "label": f"{row['name']}: {row['model']} at {row['host']}"})
        docs = [{"value": f"doc:{gid}", "label": f"{document_title(f)} ({gid})"}
                for gid, f in reversed(list(document_folders().items()))]
        return render_template("generate.html", tdef=tdef, values=values, message=message,
                               scope_type=scope_shape()[0], providers=gs.providers(), own=own,
                               has_connections=bool(cred.load_profiles()), docs=docs, modes=gs.SEND_MODE_LABELS,
                               evidence_ok=state.run.evidence_mode == "full")

    def documents_default() -> str:
        """Beside the results folder, except for pasted code, whose results live in a temporary folder."""
        if state.workdir is not None and state.run.out_dir.is_relative_to(state.workdir):
            return str(Path.home() / "Documents" / "plsql-translator-documents")
        return str(gs.default_documents_dir(state.run))

    @app.post("/generate/preview")
    def generate_preview():
        if (r := need_run()) is not None:
            return r
        state.form = {k: v for k, v in request.form.items() if k != "csrf"}
        try:
            inputs, docs_dir, provider_id = form_inputs(request.form)
            gs.check_documents_dir(state.run, docs_dir)
            provider = provider_for(provider_id)
            gs.check_mode_for(provider, inputs.send_mode)
            preview = gs.build_preview(state.run, inputs)
        except (gs.GenerationError, SettingsError) as exc:
            state.message = str(exc)
            return redirect(url_for("generate"))
        with state.lock:
            state.pending = {"inputs": inputs, "documents_dir": docs_dir, "provider_id": provider_id,
                             "request_sha256": preview.request_sha256}
        return render_template("preview.html", p=preview, provider=provider, docs_dir=docs_dir)

    @app.post("/generate/submit")
    def generate_submit():
        if (r := need_run()) is not None:
            return r
        pending = state.pending
        if pending is None or request.form.get("request_sha256") != pending["request_sha256"]:
            state.message = "That preview is no longer current; preview the request again."
            return redirect(url_for("generate"))
        if request.form.get("consent") != "yes":
            state.message = "Tick the consent box after reviewing what will be sent."
            return redirect(url_for("generate"))
        if state.sending is not None and not state.sending.finished:
            return redirect(url_for("generate_sending"))
        try:
            extra = {}
            if pending["provider_id"].startswith("byo:"):
                provider = own_provider(pending["provider_id"][4:])
                extra = {"provider": provider, "model": provider.settings.model}
        except SettingsError as exc:
            state.message = str(exc)
            return redirect(url_for("generate"))
        job = SendJob(label=extra["provider"].label if extra else "the offline demo", sends_data=bool(extra))
        run, inputs = state.run, pending["inputs"]

        def work():
            try:
                result = gs.submit(run, inputs, previewed_request_sha256=pending["request_sha256"], consent=True,
                                   provider_id=pending["provider_id"], documents_dir=pending["documents_dir"],
                                   progress=job.reached, **extra)
                job.generation_id, job.folder = result.generation_id, result.folder
            except gs.GenerationError as exc:
                job.error = str(exc)
            except Exception as exc:                       # noqa: BLE001 - shown to the user, never lost
                job.error = f"the document could not be created: {exc}"
            finally:
                job.finished = True

        with state.lock:
            state.pending = None
            state.sending = job
        job.thread = threading.Thread(target=work, name="ai-document", daemon=True)
        job.thread.start()
        return redirect(url_for("generate_sending"))

    @app.get("/generate/sending")
    def generate_sending():
        """What the request is doing, refreshed every second until the document is ready."""
        job = state.sending
        if job is None:
            return redirect(url_for("documents"))
        if job.finished:
            with state.lock:
                state.sending = None
                if job.error:
                    state.message = job.error
                    return redirect(url_for("generate"))
                state.documents[job.generation_id] = job.folder
                for k in ("send_mode", "strip_comments", "strip_strings", "improve_source"):   # not carried over
                    state.form.pop(k, None)
            return redirect(url_for("document_view", id=job.generation_id))
        return render_template("sending.html", job=job, stages=STAGES, steps=SendJob.STEPS)

    def _document_folder(gen_id: str) -> Path:
        folder = state.documents.get(gen_id)
        if folder is None:
            abort(404)
        return folder

    @app.get("/documents")
    def documents():
        rows = []
        for gen_id, folder in reversed(list(state.documents.items())):
            record = json.loads((folder / "generation.json").read_text(encoding="utf-8"))
            mode = gs.send_mode_of(record.get("send_mode"))
            rows.append({"id": gen_id, "folder": folder, "status": record["status"], "created": record["created_at"],
                         "units": len(record["scope"]["unit_ids"]), "mode": mode,
                         "mode_label": gs.SEND_MODE_LABELS[mode]})
        return render_template("documents.html", rows=rows)

    @app.get("/document")
    def document_view():
        folder = _document_folder(request.args.get("id", ""))
        record = json.loads((folder / "generation.json").read_text(encoding="utf-8"))
        md = folder / "document.md"
        return render_template("document.html", record=record, folder=folder,
                               markdown=md.read_text(encoding="utf-8") if md.is_file() else None)

    @app.get("/document/download")
    def document_download():
        gen_id = request.args.get("id", "")
        md = _document_folder(gen_id) / "document.md"
        if not md.is_file():
            abort(404)
        return send_file(md, mimetype="text/markdown", as_attachment=True, download_name=f"{gen_id}.md")

    return app


def _open(state: UiState, folder: str) -> bool:
    try:
        run = rs.load_run(folder)
    except rs.RunLoadError as exc:
        state.message = str(exc)
        return False
    with state.lock:
        state.run, state.scope, state.pending, state.form = run, set(), None, {}
        path = str(run.out_dir)
        state.recent = [path] + [p for p in state.recent if p != path][:7]
    return True


def _whole_number(text: str) -> int | None:
    try:
        return int(text.strip())
    except (ValueError, AttributeError):
        return None


def _inside(path: Path, folder: Path) -> bool:
    try:
        Path(path).resolve().relative_to(Path(folder).resolve())
        return True
    except ValueError:
        return False


def open_folder(folder: Path) -> bool:
    """Show a results folder in File Explorer (Windows only). Only folders of the open results reach here."""
    if os.name != "nt" or not Path(folder).is_dir():
        return False
    try:
        os.startfile(str(folder))          # noqa: S606 - a local folder of the user's own results
        return True
    except OSError:
        return False


def app_window_browser() -> str | None:
    """Edge or Chrome, which can open a page as its own app window (no address bar or tabs)."""
    roots = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    for rel in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
        for root in roots:
            if root and (Path(root) / rel).is_file():
                return str(Path(root) / rel)
    return None


def app_data_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "plsql-translator"


def open_window(url: str, app_mode: bool) -> subprocess.Popen | None:
    """Open the page. In app mode, use a private browser profile so the window is a process of its own,
    which Quit can close without touching the user's normal browser windows."""
    import webbrowser

    exe = app_window_browser() if app_mode else None
    if exe:
        try:
            profile = app_data_dir() / "browser-profile"
            profile.mkdir(parents=True, exist_ok=True)
            return subprocess.Popen([exe, f"--app={url}", f"--user-data-dir={profile}", "--no-first-run",
                                     "--no-default-browser-check", "--window-size=1440,920"])
        except OSError:
            pass
    webbrowser.open(url)
    return None


def cookie_name(port: int) -> str:
    """One cookie per port. Browsers share 127.0.0.1 cookies across ports, so with a single name a second
    copy of the program would replace the first copy's cookie and lock its window out."""
    return f"{COOKIE}_{port}"


def instance_file() -> Path:
    return app_data_dir() / "running.json"


def running_instance() -> str | None:
    """The launch link of a copy of the program that is already running for this Windows user, or None.
    The file lives in the user's own %LOCALAPPDATA%; the copy must answer on its port with that token."""
    import urllib.request

    try:
        info = json.loads(instance_file().read_text(encoding="utf-8"))
        port, token = int(info["port"]), str(info["token"])
        req = urllib.request.Request(f"http://127.0.0.1:{port}/alive",
                                     headers={"Cookie": f"{cookie_name(port)}={token}"})
        with urllib.request.urlopen(req, timeout=2) as resp:
            if resp.status != 204:
                return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return f"http://127.0.0.1:{port}/?{urlencode({'token': token})}"


def claim_instance(port: int, token: str) -> None:
    try:
        path = instance_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": os.getpid(), "port": port, "token": token}), encoding="utf-8")
    except OSError:
        pass


def release_instance() -> None:
    try:
        info = json.loads(instance_file().read_text(encoding="utf-8"))
        if info.get("pid") == os.getpid():
            instance_file().unlink()
    except (OSError, ValueError):
        pass


def close_window(window: subprocess.Popen | None) -> None:
    if window is not None and window.poll() is None:
        try:
            window.terminate()
        except OSError:
            pass


def sweep_temp(max_age_hours: int = 24) -> int:
    """Remove pasted-code folders left by a run that was killed (for example by a Windows shutdown).
    Only folders older than a day are touched, so a second copy that is running keeps its own."""
    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    for folder in Path(tempfile.gettempdir()).glob("plsql-translator-*"):
        try:
            if folder.is_dir() and folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    return removed


def warm_in_background(app: Flask) -> None:
    from ..parser.warmup import warm_up

    ready = app.config["READY"]
    ready.clear()

    def work():
        try:
            warm_up()
        finally:
            ready.set()

    threading.Thread(target=work, name="parser-warm-up", daemon=True).start()


def idle_expired(app: Flask, minutes: int) -> bool:
    """No request for `minutes`, and no folder analysis still running."""
    state = app.extensions["plsql_state"]
    busy = state.job is not None and not state.job.finished
    return not busy and time.monotonic() - app.config["LAST_SEEN"] > minutes * 60


def watch_idle(app: Flask, minutes: int, stop) -> None:
    """Stop the server once idle_expired (checked every 15 seconds)."""
    def loop():
        while not idle_expired(app, minutes):
            time.sleep(15)
        stop()

    threading.Thread(target=loop, name="idle-exit", daemon=True).start()


def serve(results: str | None, host: str, port: int, open_browser: bool, app_mode: bool = False,
          idle_exit: int | None = None) -> int:
    """Run the GUI until Ctrl+C, Quit or the idle limit. Returns a CLI exit code."""
    import logging

    from werkzeug.serving import make_server

    if host != "127.0.0.1":
        print("error: the GUI only listens on 127.0.0.1 (loopback); other hosts are not supported")
        return 2
    if app_mode and not results:
        # The shortcut, started again while the program runs (double-click, or reopened after closing the
        # window): open a window on the running copy instead of starting a second one.
        existing = running_instance()
        if existing:
            open_window(existing, app_mode)
            return 0
    token = secrets.token_urlsafe(32)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)     # request lines would echo the launch token
    app = create_app(token, [], results)
    server = make_server(host, port, app, threaded=True)
    real_port = server.server_port
    app.config["ALLOWED_HOSTS"] = {f"127.0.0.1:{real_port}", f"localhost:{real_port}"}
    app.config["COOKIE"] = cookie_name(real_port)
    if app_mode:
        claim_instance(real_port, token)
    url = f"http://127.0.0.1:{real_port}/?{urlencode({'token': token})}"
    app.config["SHUTDOWN"] = server.shutdown
    if idle_exit:
        watch_idle(app, idle_exit, server.shutdown)
    sweep_temp()
    warm_in_background(app)
    state = app.extensions["plsql_state"]
    if results and state.run is None:
        print(f"warning: could not open {results}: {state.message}")
    print(f"PLSQuawk is running at:\n  {url}\n"
          "Only this computer can reach it. Keep this window open; press Ctrl+C or choose Quit to stop.")
    window = open_window(url, app_mode) if open_browser else None
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        release_instance()
        close_window(window)
        if state.workdir is not None:
            shutil.rmtree(state.workdir, ignore_errors=True)
    return 0
