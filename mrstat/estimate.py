"""LLM-based effort estimate of a merge request from its combined (final) diff.

The model is deliberately "blind": it gets the task description (MR + referenced tickets'
summary/description), a file overview and the filtered combined diff - but no Jira
estimates, story points, booked time or commit-time effort, so it cannot anchor on them.
It estimates the effort the *final change* represents; trial and error that left no trace
in the result is intentionally not part of it.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
from dataclasses import dataclass, field

from mrstat import db as dbm
from mrstat.config import Config
from mrstat.db import Database
from mrstat.diffprep import (CleanOptions, FileFacts, applied_heuristics, clean, facts_line,
                             facts_summary)
from mrstat.llm_client import LLMClient, LLMError, parse_json_object
from mrstat.timeutil import iso, utcnow

log = logging.getLogger(__name__)

PROMPT_VERSION = "v3"  # v2: cleaned diff + facts table; v3: rename markers, mechanical share

BREAKDOWN_KEYS = ["implementation", "tests", "refactoring", "config_infra", "other"]

ESTIMATE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["hours_low", "hours_likely", "hours_high", "breakdown",
                 "complexity_factors", "confidence", "rationale"],
    "properties": {
        "hours_low": {"type": "number"},
        "hours_likely": {"type": "number"},
        "hours_high": {"type": "number"},
        "breakdown": {
            "type": "object", "additionalProperties": False, "required": BREAKDOWN_KEYS,
            "properties": {k: {"type": "number"} for k in BREAKDOWN_KEYS},
        },
        "complexity_factors": {"type": "array", "items": {"type": "string"}},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "rationale": {"type": "string"},
    },
}

SYSTEM_PROMPT = """\
You estimate software development effort for merge requests in an enterprise software product.

You receive the task description (merge request text and the linked tickets), a table of the \
changed files, and the combined diff of the final change (target branch -> merged result).

The diff has been cleaned automatically: whitespace-only changes, comment-only lines and \
import/include lines are removed, moved code is shown as a single line \
"~ [N lines moved to/from ...]", and lines that only rename identifiers are shown as \
"~ [N line pairs only rename: old -> new]". Context is reduced to one line around each change; "@@ name" \
lines name the function or section a change is in. The file table shows, per file, the \
category, the raw size, what is still shown, and what was removed as noise; the \
"mechanical share" line says how much of the change is moves, renames and whitespace. Some files are \
listed but not shown at all (generated, lock files, binaries, deleted files); treat them as \
near-zero effort unless the task clearly required hand-written work there.

Estimate the hands-on effort in hours that an experienced developer who already knows this \
codebase would need to produce exactly this final change: understanding the task, writing \
and adjusting code and tests, local debugging, and addressing typical review feedback. \
Exclude meetings, waiting time, coordination, and dead ends that left no trace in the result.

Guidance:
- Lines changed are not effort. Mechanical changes (renames, moved code, formatting, \
boilerplate, generated-looking code, simple config) are cheap. Subtle logic, concurrency, \
data or schema migrations, security-relevant code, public API changes, cross-cutting \
changes and tricky test setups are expensive.
- Give a realistic range: hours_low <= hours_likely <= hours_high.
- breakdown splits hours_likely into implementation, tests, refactoring, config_infra and \
other; its values must sum to hours_likely.
- confidence reflects how well the diff and description let you judge the effort.
- rationale: 2-5 sentences naming the main effort drivers.

Answer with a single JSON object and nothing else, exactly in this form:
{"hours_low": 2.0, "hours_likely": 4.0, "hours_high": 8.0,
 "breakdown": {"implementation": 2.5, "tests": 1.0, "refactoring": 0.5, "config_infra": 0.0, "other": 0.0},
 "complexity_factors": ["..."], "confidence": "medium", "rationale": "..."}"""

SUMMARY_PROMPT = """\
You summarize part of a large merge request so that someone else can later estimate the \
development effort without seeing the code. For each file or group of related files in the \
diff below, describe concisely what changed and how: new logic vs. mechanical edits, \
algorithms, data structures, error handling, tests, migrations, notable difficulty. \
Do not estimate hours. Plain text, at most about 400 words."""


@dataclass
class FileEntry:
    path: str
    added: int
    deleted: int
    status: str  # added | deleted | renamed | modified
    diff: str
    excluded: str | None = None  # reason, or None if the diff is sent
    facts: FileFacts | None = None
    cleaned: bool = False  # diff went through the cleanup (i.e. was meant to be sent)


@dataclass
class ChangeStats:
    """Changed lines of the files whose diff goes through the cleanup."""
    raw: int = 0
    shown: int = 0
    mechanical: int = 0  # moved + renamed + whitespace

    @property
    def residual_share(self) -> float | None:
        return self.shown / self.raw if self.raw else None

    def is_mechanical(self, threshold: float) -> bool:
        return self.raw > 0 and self.shown / self.raw <= threshold


def change_stats(files: list[FileEntry]) -> ChangeStats:
    st = ChangeStats()
    for f in files:
        if f.cleaned and f.facts:
            st.raw += f.facts.raw_added + f.facts.raw_deleted
            st.shown += f.facts.added + f.facts.deleted
            st.mechanical += f.facts.mechanical
    return st


@dataclass
class PreparedInput:
    project_id: int
    iid: int
    header: str  # MR + tickets + file overview
    files: list[FileEntry]
    strategy: str  # full | summarize | truncate | skip
    chunks: list[str] = field(default_factory=list)  # diff chunks (summarize/truncate)
    notes: list[str] = field(default_factory=list)
    pipeline: dict = field(default_factory=dict)  # heuristics that changed the input: {name: version}
    stats: ChangeStats = field(default_factory=ChangeStats)
    mechanical: bool = False

    @property
    def included(self) -> list[FileEntry]:
        return [f for f in self.files if not f.excluded]

    @property
    def diff_chars(self) -> int:
        return sum(len(_file_block(f)) for f in self.included)

    def all_messages(self) -> list[dict]:
        """Every message that would be sent (summary calls with their chunks, then the final
        call with placeholder summaries)."""
        if self.strategy == "skip":
            return []
        msgs = []
        if self.strategy == "summarize":
            for i in range(len(self.chunks)):
                msgs += self.summary_messages(i)
        return msgs + self.final_messages()

    def input_hash(self, model: str) -> str:
        """Hash of the complete prompt (system prompts included), model and strategy, so the
        cache stays correct even when a prompt change forgets to bump PROMPT_VERSION."""
        h = hashlib.sha256()
        parts = [PROMPT_VERSION, model, self.strategy]
        for m in self.all_messages():
            parts += [m["role"], m["content"]]
        for part in parts:
            h.update(part.encode("utf-8", "replace"))
            h.update(b"\0")
        return h.hexdigest()

    def final_messages(self, summaries: list[str] | None = None) -> list[dict]:
        if self.strategy == "summarize":
            if summaries is None:
                summaries = [f"[summary of diff part {i + 1} - produced by the model at run time]"
                             for i in range(len(self.chunks))]
            body = ("# Change summaries\nThe diff was too large to include; it was summarized "
                    "per file group:\n\n" + "\n\n".join(
                        f"## Part {i + 1}\n{s}" for i, s in enumerate(summaries)))
        elif self.strategy == "truncate":
            body = "# Diff (truncated - see notes in the file overview)\n" + "".join(self.chunks)
        else:
            body = "# Diff\n" + "".join(_file_block(f) for f in self.included)
        return [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": f"{self.header}\n{body}"}]

    def summary_messages(self, i: int) -> list[dict]:
        return [{"role": "system", "content": SUMMARY_PROMPT},
                {"role": "user", "content": f"{self.header}\n# Diff part {i + 1} of {len(self.chunks)}\n"
                                            f"{self.chunks[i]}"}]

    @property
    def planned_calls(self) -> int:
        return {"skip": 0, "summarize": len(self.chunks) + 1}.get(self.strategy, 1)


def _file_block(f: FileEntry) -> str:
    a, d = (f.facts.added, f.facts.deleted) if f.facts else (f.added, f.deleted)
    return f"\n--- {f.path} ({f.status}, +{a} -{d})\n{f.diff.rstrip()}\n"


def apply_cleanup(files: list[FileEntry], cfg: Config) -> None:
    """Clean the diffs of the files that will be sent (in place) and attach facts to all."""
    lc = cfg.llm
    on = lc.clean_diff
    opts = CleanOptions(whitespace=on and lc.strip_whitespace_changes, moves=on and lc.detect_moves,
                        min_move_block=lc.min_move_block, comments=on and lc.strip_comments,
                        imports=on and lc.strip_imports,
                        context_lines=lc.context_lines if on else 1_000_000,
                        renames=on and lc.detect_renames, min_rename_lines=lc.min_rename_lines)
    sent = [f for f in files if not f.excluded]
    for f, c in zip(sent, clean([(f.path, f.status, f.diff) for f in sent], opts)):
        f.facts = c.facts
        f.cleaned = True
        f.diff = c.render()
        if not c.hunks:
            f.excluded = "only whitespace/comment/import changes"
    rest = [f for f in files if f.facts is None]
    off = CleanOptions(whitespace=False, moves=False, comments=False, imports=False,
                       context_lines=1_000_000)
    for f, c in zip(rest, clean([(f.path, f.status, f.diff) for f in rest], off)):
        f.facts = c.facts


def _count_lines(diff: str) -> tuple[int, int]:
    added = deleted = 0
    for line in diff.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            deleted += 1
    return added, deleted


def _excluded_by(path: str, patterns: list[str]) -> str | None:
    for pat in patterns:
        if fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(path, "*/" + pat):
            return f"matches {pat}"
    return None


def classify_files(raw_diffs: list[dict], cfg: Config) -> list[FileEntry]:
    lc = cfg.llm
    out = []
    for d in raw_diffs:
        path = d.get("new_path") or d.get("old_path") or "?"
        diff = d.get("diff") or ""
        added, deleted = _count_lines(diff)
        if d.get("new_file"):
            status = "added"
        elif d.get("deleted_file"):
            status = "deleted"
        elif d.get("renamed_file"):
            status = f"renamed from {d.get('old_path')}"
        else:
            status = "modified"
        reason = _excluded_by(path, lc.exclude)
        if not reason and d.get("generated_file"):
            reason = "generated (GitLab)"
        if not reason and (d.get("too_large") or d.get("collapsed")) and not diff.strip():
            reason = "diff not provided by GitLab (too large)"
        if not reason and not diff.strip():
            reason = "no textual diff (binary, mode change or pure rename)"
        if not reason and diff.lstrip().startswith("Binary files"):
            reason = "binary"
        if not reason and status == "deleted" and not lc.include_deleted_content:
            reason = "deleted file (content not sent)"
        out.append(FileEntry(path, added, deleted, status, diff, reason))
    return out


def _clip(text: str | None, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[... description truncated, {len(text) - limit} more characters]"


def build_header(mr: dict, tickets: list[dict], files: list[FileEntry], cfg: Config) -> str:
    lim = cfg.llm.ticket_description_chars
    lines = ["# Merge request",
             f"Title: {mr.get('title') or ''}",
             f"Branches: {mr.get('source_branch')} -> {mr.get('target_branch')}",
             "Description:", _clip(mr.get("description"), lim * 2) or "(none)", ""]
    if tickets:
        lines.append("# Linked tickets")
        for t in tickets:
            lines.append(f"## {t['key']} ({t.get('issue_type') or 'ticket'}): {t.get('summary') or ''}")
            if t.get("description"):
                lines.append(_clip(t["description"], lim))
            lines.append("")
    facts = [f.facts for f in files if f.facts]
    lines.append(f"# Changed files: {facts_summary(facts)}")
    st = change_stats(files)
    if st.raw:
        lines.append(f"Mechanical share: {st.mechanical} of {st.raw} changed lines in the shown files "
                     f"are moved code, renames or whitespace; {st.shown} remain in the diff"
                     + (" - this looks like a mechanical refactoring."
                        if st.is_mechanical(cfg.llm.mechanical_threshold) else "."))
    for f in files:
        lines.append(facts_line(f.facts, f.excluded) if f.facts else
                     f"{f.path} | {f.status} | +{f.added} -{f.deleted}"
                     + (f" | not shown: {f.excluded}" if f.excluded else ""))
    return "\n".join(lines) + "\n"


def _chunk(files: list[FileEntry], size: int) -> tuple[list[str], list[str]]:
    """Group file blocks into chunks of at most `size` chars; oversize files are cut with a
    visible marker. Returns (chunks, notes)."""
    chunks, notes, cur = [], [], ""
    for f in files:
        block = _file_block(f)
        if len(block) > size:
            keep = max(size - 200, 1000)
            notes.append(f"{f.path}: diff truncated to {keep} of {len(block)} characters")
            block = block[:keep] + f"\n[... diff of {f.path} truncated: {len(block) - keep} more characters]\n"
        if cur and len(cur) + len(block) > size:
            chunks.append(cur)
            cur = ""
        cur += block
    if cur:
        chunks.append(cur)
    return chunks, notes


@dataclass
class EstimateRun:
    """Outcome of estimating a batch of MRs."""
    new: int = 0        # LLM was called
    cached: int = 0     # unchanged input, existing estimate kept
    skipped: int = 0    # too large with large_mr_strategy = "skip"
    failed: list = field(default_factory=list)  # (project_id, iid, error)

    def summary(self) -> str:
        return (f"{self.new} new, {self.cached} unchanged, {self.skipped} skipped (too large), "
                f"{len(self.failed)} failed")


class Estimator:
    def __init__(self, cfg: Config, db: Database, gitlab, llm: LLMClient | None = None):
        self.cfg, self.db, self.gl, self.llm = cfg, db, gitlab, llm
        self.last_outcome = ""  # "new" | "cached" | "skipped" after estimate()
        self._prepared: dict[tuple[int, int], PreparedInput] = {}  # from outdated(), used once

    def missing(self, since: str | None = None, until: str | None = None) -> list[tuple[int, int]]:
        """MRs in the database without an estimate from the current model and prompt version
        (most recent first). Works from the database alone; whether an existing estimate is
        still current for a changed diff is only known after fetching the diff."""
        from mrstat.queries import _window

        params: list = [self.llm.model if self.llm else "", PROMPT_VERSION]
        sql = ("SELECT m.project_id, m.iid FROM mrs m WHERE NOT EXISTS (SELECT 1 FROM llm_estimates l "
               "WHERE l.project_id=m.project_id AND l.iid=m.iid AND l.model=? AND l.prompt_version=?)")
        sql += _window("COALESCE(m.merged_at, m.updated_at)", since, until, params)
        sql += " ORDER BY COALESCE(m.merged_at, m.updated_at) DESC"
        with self.db.connect() as conn:
            return [(r[0], r[1]) for r in conn.execute(sql, params)]

    def outdated(self, since: str | None = None, until: str | None = None, limit: int | None = None,
                 progress=None) -> tuple[list[tuple[int, int, list[str]]], list[tuple[int, int, str]]]:
        """MRs whose current estimate (this model) was made from a different input than the
        current pipeline produces now. Fetches each MR's diff (no LLM call). Returns
        ([(project_id, iid, reasons)], [(project_id, iid, error)]); the prepared inputs are
        kept, so a following run() doesn't fetch them again."""
        from mrstat.progress import Progress
        from mrstat.queries import _window

        progress = progress or Progress()
        params: list = [self.llm.model if self.llm else ""]
        sql = ("SELECT l.* FROM llm_estimates l JOIN mrs m ON m.project_id=l.project_id AND m.iid=l.iid "
               "WHERE l.model=? AND l.rowid=(SELECT x.rowid FROM llm_estimates x "
               "WHERE x.project_id=l.project_id AND x.iid=l.iid AND x.model=l.model "
               "ORDER BY x.created_at DESC, x.rowid DESC LIMIT 1)")
        sql += _window("COALESCE(m.merged_at, m.updated_at)", since, until, params)
        sql += " ORDER BY COALESCE(m.merged_at, m.updated_at) DESC"
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(sql, params)]
        if limit:
            rows = rows[:limit]
        out, failed = [], []
        progress.phase("check inputs", len(rows))
        for row in rows:
            key = (row["project_id"], row["iid"])
            try:
                prep = self.prepare(*key)
            except Exception as exc:  # noqa: BLE001
                failed.append((*key, str(exc)))
                log.debug("preparing %s!%s failed", *key, exc_info=True)
                progress.note(f"FAILED {key[0]}!{key[1]}: {exc}")
                progress.advance()
                continue
            if prep.strategy != "skip" and prep.input_hash(self.llm.model) != row["input_hash"]:
                self._prepared[key] = prep
                out.append((*key, outdated_reasons(row, prep)))
            progress.advance(f"{key[0]}!{key[1]} ({len(out)} outdated)")
        progress.done()
        return out, failed

    def run(self, targets, progress=None) -> EstimateRun:
        """Estimate each (project_id, iid); unchanged inputs are not sent again."""
        from mrstat.progress import Progress

        progress = progress or Progress()
        out = EstimateRun()
        targets = list(dict.fromkeys(targets))  # de-duplicate, keep order
        progress.phase("LLM estimates", len(targets))
        for pid, iid in targets:
            try:
                self.estimate(pid, iid)
                setattr(out, self.last_outcome, getattr(out, self.last_outcome) + 1)
            except Exception as exc:  # noqa: BLE001
                out.failed.append((pid, iid, str(exc)))
                log.debug("LLM estimate failed for %s!%s", pid, iid, exc_info=True)
                progress.note(f"LLM FAILED {pid}!{iid}: {exc}")
            progress.advance(f"{pid}!{iid} ({out.new} new, {out.cached} unchanged)")
        progress.done()
        return out

    def prepare(self, project_id: int, iid: int) -> PreparedInput:
        with self.db.connect() as conn:
            mr = conn.execute("SELECT * FROM mrs WHERE project_id=? AND iid=?", (project_id, iid)).fetchone()
            if not mr:
                raise ValueError(f"MR {project_id}!{iid} is not in the database - analyze it first")
            tickets = [dict(r) for r in conn.execute(
                "SELECT i.key, i.summary, i.description, i.issue_type FROM mr_issues mi "
                "JOIN issues i ON i.key=mi.issue_key WHERE mi.project_id=? AND mi.iid=? AND i.found=1 "
                "ORDER BY i.key", (project_id, iid))]
        files = classify_files(self.gl.mr_diffs(project_id, iid), self.cfg)
        apply_cleanup(files, self.cfg)
        header = build_header(dict(mr), tickets, files, self.cfg)
        prep = PreparedInput(project_id, iid, header, files, "full")
        prep.pipeline = applied_heuristics([f.facts for f in files if f.cleaned and f.facts],
                                           excluded=any(not f.cleaned for f in files))
        prep.stats = change_stats(files)
        prep.mechanical = prep.stats.is_mechanical(self.cfg.llm.mechanical_threshold)

        lc = self.cfg.llm
        total = len(header) + prep.diff_chars
        if total > lc.max_input_chars:
            strategy = lc.large_mr_strategy
            prep.strategy = strategy
            if strategy == "summarize":
                prep.chunks, prep.notes = _chunk(prep.included, lc.chunk_chars)
                prep.notes.insert(0, f"input {total} chars > max_input_chars {lc.max_input_chars}: "
                                     f"diff summarized in {len(prep.chunks)} part(s)")
            elif strategy == "truncate":
                chunks, notes = _chunk(prep.included, max(lc.max_input_chars - len(header), 10_000))
                prep.chunks = chunks[:1]
                prep.notes = [f"input {total} chars > max_input_chars: only the first "
                              f"{len(prep.chunks[0]) if prep.chunks else 0} diff characters are sent", *notes]
            else:
                prep.strategy = "skip"
                prep.notes = [f"input {total} chars > max_input_chars {lc.max_input_chars}: skipped"]
        return prep

    def cached(self, prep: PreparedInput):
        with self.db.connect() as conn:
            return conn.execute(
                "SELECT * FROM llm_estimates WHERE project_id=? AND iid=? AND input_hash=?",
                (prep.project_id, prep.iid, prep.input_hash(self.llm.model))).fetchone()

    def estimate(self, project_id: int, iid: int, *, force: bool = False) -> dict | None:
        """Estimate and store. Returns the stored row (dict), or None if skipped."""
        if self.llm is None:
            raise ValueError("no LLM configured")
        self.last_outcome = ""
        prep = self._prepared.pop((project_id, iid), None) or self.prepare(project_id, iid)
        if prep.strategy == "skip":
            log.warning("%s!%s: %s", project_id, iid, "; ".join(prep.notes))
            self.last_outcome = "skipped"
            return None
        if not force:
            hit = self.cached(prep)
            if hit:
                log.info("%s!%s: estimate unchanged (cached)", project_id, iid)
                self.last_outcome = "cached"
                return dict(hit)

        p_tok = c_tok = calls = 0
        notes = list(prep.notes)

        def check(msgs, res):
            note = truncation_note(msgs, res.prompt_tokens)
            if note:
                log.warning("%s!%s: %s", project_id, iid, note)
                if note not in notes:
                    notes.append(note)

        summaries = None
        if prep.strategy == "summarize":
            summaries = []
            for i in range(len(prep.chunks)):
                msgs = prep.summary_messages(i)
                res = self.llm.chat(msgs)
                check(msgs, res)
                summaries.append(res.text.strip())
                p_tok, c_tok, calls = p_tok + res.prompt_tokens, c_tok + res.completion_tokens, calls + 1

        messages = prep.final_messages(summaries)
        data = None
        for attempt in range(2):
            res = self.llm.chat(messages, json_schema=ESTIMATE_SCHEMA, schema_name="effort_estimate")
            check(messages, res)
            p_tok, c_tok, calls = p_tok + res.prompt_tokens, c_tok + res.completion_tokens, calls + 1
            try:
                data = validate_estimate(parse_json_object(res.text))
                break
            except LLMError as exc:
                if attempt:
                    raise
                log.warning("%s!%s: invalid estimate (%s), retrying once", project_id, iid, exc)
                messages = messages + [
                    {"role": "assistant", "content": res.text},
                    {"role": "user", "content": f"That was not valid: {exc}. Reply with only the JSON object."}]

        row = {
            "project_id": project_id, "iid": iid, "model": self.llm.model,
            "prompt_version": PROMPT_VERSION, "input_hash": prep.input_hash(self.llm.model),
            "created_at": iso(utcnow()),
            "hours_low": data["hours_low"], "hours_likely": data["hours_likely"],
            "hours_high": data["hours_high"], "confidence": data["confidence"],
            "breakdown": json.dumps(data["breakdown"]),
            "complexity": json.dumps(data["complexity_factors"]),
            "rationale": data["rationale"], "strategy": prep.strategy,
            "input_chars": sum(len(m["content"]) for m in messages),
            "files_included": len(prep.included),
            "files_excluded": len(prep.files) - len(prep.included),
            "prompt_tokens": p_tok, "completion_tokens": c_tok, "calls": calls,
            "notes": "\n".join(notes) or None,
            "pipeline": json.dumps(prep.pipeline, sort_keys=True),
            "residual_share": prep.stats.residual_share,
            "mechanical": int(prep.mechanical),
        }
        with self.db.connect() as conn:
            dbm.insert_llm_estimate(conn, row)
        self.last_outcome = "new"
        return row


def outdated_reasons(row: dict, prep: PreparedInput) -> list[str]:
    """Why a stored estimate's input differs from what would be sent now."""
    reasons = []
    if row.get("prompt_version") != PROMPT_VERSION:
        reasons.append(f"prompt {row.get('prompt_version')} -> {PROMPT_VERSION}")
    if row.get("pipeline") is None:
        reasons.append("estimated before heuristics were recorded")
    else:
        old, new = json.loads(row["pipeline"]), prep.pipeline
        for k in sorted(set(old) | set(new)):
            if k not in old:
                reasons.append(f"{k} now applies")
            elif k not in new:
                reasons.append(f"{k} no longer applies")
            elif old[k] != new[k]:
                reasons.append(f"{k} v{old[k]} -> v{new[k]}")
    if row.get("strategy") and row["strategy"] != prep.strategy:
        reasons.append(f"strategy {row['strategy']} -> {prep.strategy}")
    return reasons or ["diff, ticket text or settings changed"]


# Code and prose take roughly 3-4 characters per token. If the server reports far fewer prompt
# tokens than that, it most likely cut the prompt (e.g. Ollama with a small num_ctx).
CHARS_PER_TOKEN_SUSPICIOUS = 7.0


def truncation_note(messages: list[dict], prompt_tokens: int) -> str | None:
    chars = sum(len(m["content"]) for m in messages)
    if prompt_tokens and chars / prompt_tokens > CHARS_PER_TOKEN_SUSPICIOUS:
        return (f"server counted only {prompt_tokens} prompt tokens for {chars} characters "
                f"(~{chars // 4} expected): the input was probably truncated - check the model's "
                f"context window (Ollama: OLLAMA_CONTEXT_LENGTH / num_ctx)")
    return None


def validate_estimate(d: dict) -> dict:
    try:
        lo, likely, hi = (float(d["hours_low"]), float(d["hours_likely"]), float(d["hours_high"]))
        bd = {k: float((d.get("breakdown") or {}).get(k, 0) or 0) for k in BREAKDOWN_KEYS}
    except (KeyError, TypeError, ValueError) as exc:
        raise LLMError(f"missing or non-numeric field: {exc}") from exc
    if min(lo, likely, hi) < 0:
        raise LLMError("negative hours")
    lo, likely, hi = sorted((lo, likely, hi))
    conf = str(d.get("confidence", "low")).lower()
    return {
        "hours_low": lo, "hours_likely": likely, "hours_high": hi, "breakdown": bd,
        "complexity_factors": [str(x) for x in (d.get("complexity_factors") or [])],
        "confidence": conf if conf in ("low", "medium", "high") else "low",
        "rationale": str(d.get("rationale", "")),
    }


def format_dry_run(prep: PreparedInput) -> str:
    msgs = prep.final_messages()
    chars = sum(len(m["content"]) for m in msgs) + sum(len(c) for c in prep.chunks if prep.strategy == "summarize")
    out = [f"Dry run for {prep.project_id}!{prep.iid} - nothing is sent.",
           f"  files: {len(prep.files)} total, {len(prep.included)} with diff sent, "
           f"{len(prep.files) - len(prep.included)} listed only",
           f"  strategy: {prep.strategy}, LLM calls: {prep.planned_calls}",
           f"  input: {chars} characters (~{chars // 4} tokens, rough estimate at 4 chars/token)"]
    facts = [f.facts for f in prep.files if f.facts]
    raw = sum(f.raw_added + f.raw_deleted for f in facts)
    shown = sum(f.facts.added + f.facts.deleted for f in prep.included if f.facts)
    noise = {k: sum(getattr(f, k) for f in facts)
             for k in ("moved", "renamed", "whitespace", "comments", "imports")}
    out.append(f"  changed lines: {raw} raw, {shown} shown; removed as noise: "
               + ", ".join(f"{v} {k}" for k, v in noise.items()))
    st = prep.stats
    if st.raw:
        out.append(f"  mechanical share: {st.mechanical} of {st.raw} lines, {st.shown} remain "
                   f"({100 * st.residual_share:.0f}%)"
                   + (" -> flagged as mechanical refactoring" if prep.mechanical else ""))
    out.append("  heuristics applied: "
               + (", ".join(f"{k} v{v}" for k, v in prep.pipeline.items()) or "none"))
    out += [f"  note: {n}" for n in prep.notes]
    out.append("")
    out.append("  Files not sent:")
    for f in prep.files:
        if f.excluded:
            out.append(f"    {f.path}: {f.excluded}")
    return "\n".join(out)


def format_estimate(row: dict | None, hours_per_day: float) -> str:
    if not row:
        return "  LLM estimate: skipped"
    bd = json.loads(row["breakdown"] or "{}")
    cf = json.loads(row["complexity"] or "[]")
    return "\n".join([
        f"  LLM estimate ({row['model']}, prompt {row['prompt_version']}, {row['strategy']}):",
        f"    {row['hours_low']:.1f} / {row['hours_likely']:.1f} / {row['hours_high']:.1f} h "
        f"(low / likely / high) = {row['hours_likely'] / hours_per_day:.2f} person days, "
        f"confidence {row['confidence']}",
        "    breakdown: " + ", ".join(f"{k} {v:.1f}" for k, v in bd.items()),
        "    factors: " + ("; ".join(cf) or "-"),
        f"    rationale: {row['rationale']}",
        f"    tokens: {row['prompt_tokens']} in / {row['completion_tokens']} out, {row['calls']} call(s)",
        *([f"    mechanical refactoring: only {100 * row['residual_share']:.0f}% of the changed "
           f"lines remain after cleanup"] if row.get("mechanical") else []),
        *([f"    WARNING: {n}" for n in (row.get("notes") or "").splitlines() if "truncated" in n]),
    ])
