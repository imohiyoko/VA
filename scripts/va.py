#!/usr/bin/env python3
"""VA pipeline: deterministic orchestration so small models only do small, schema-checked tasks.

Stages per run:  summarize (index files) -> review (file x checklist) -> crosscheck (one classification list)
                 -> triage (one candidate) -> report
Everything except the four LLM task types is done here, deterministically.

Python >= 3.11, standard library only.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    sys.exit("va.py needs Python 3.11+ (tomllib)")

VA_ROOT = Path(__file__).resolve().parent.parent
AGENTS = VA_ROOT / ".agents"

TAGS = [
    "http-input", "db", "shell", "filesystem", "template", "deserialize", "xml", "outbound-http",
    "auth", "session", "crypto", "config", "secrets", "ci", "container", "iac", "llm",
    "memory-unsafe", "regex",
]
KINDS = {"entry", "lib", "config", "test", "ci", "iac", "docs", "build", "other"}
SEVERITIES = ["critical", "high", "medium", "low", "info"]
SEV_ORDER = {s: i for i, s in enumerate(SEVERITIES)}
CONFIDENCE = {"high", "medium", "low"}
# "code-author": the threat is the code itself (its author, a dependency or a CI step), not an outside attacker.
ATTACKERS = {"unauthenticated", "user", "admin", "local", "ci-committer", "code-author", "unknown"}
# Categories of the malicious-code checklist (and malicious packages from osv-scanner). The report lists them
# in their own section: "is this system acting against its users?" is a separate question from "is it vulnerable?".
MALICE_CATEGORIES = {"backdoor", "data-exfiltration", "credential-harvesting", "obfuscated-payload",
                     "malicious-install-hook", "suspicious-ci", "malicious-dependency", "destructive-payload"}
STATUSES = {"confirmed", "likely", "needs_info", "false_positive"}
STAGES = ["summarize", "review", "crosscheck", "triage"]

DEFAULTS = {
    "model": "claude-haiku-5-5",
    "escalate_model": "",
    "escalate_when": ["critical", "high"],
    "retro_model": "claude-haiku-5-5",
    "runner": "claude",
    "runner_cmd": "",
    "jobs": 4,
    "max_file_bytes": 200_000,
    "chunk_lines": 400,
    "chunk_overlap": 30,
    "summary_lines": 600,
    "full_every": 4,
    "review_budget": 300,
    "rotate_per_run": 20,
    "semgrep_config": "p/default",
    "exclude": [],
    # crosscheck: permission-like string literals ("<resource>:<action>"). Override with a regex that has one group.
    "perm_pattern": "",
    "crosscheck_budget": 30,
}

DEFAULT_EXCLUDE = [
    "node_modules/**", "**/node_modules/**", "vendor/**", "**/vendor/**", "third_party/**",
    "dist/**", "build/**", "out/**", "target/**", ".venv/**", "venv/**", "__pycache__/**",
    "*.min.js", "*.min.css", "*.map", "*.lock", "package-lock.json", "pnpm-lock.yaml",
    "yarn.lock", "go.sum", "*.snap", "*.svg", "*.png", "*.jpg", "*.jpeg", "*.gif", "*.ico",
    "*.pdf", "*.woff", "*.woff2", "*.ttf", "*.zip", "*.gz", "*.jar", "*.so", "*.dll", "*.exe",
]

LANG_BY_EXT = {
    ".py": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".go": "go", ".java": "java", ".kt": "kotlin",
    ".rb": "ruby", ".php": "php", ".cs": "csharp", ".rs": "rust", ".c": "c", ".h": "c",
    ".cc": "cpp", ".cpp": "cpp", ".hpp": "cpp", ".swift": "swift", ".scala": "scala",
    ".sh": "shell", ".bash": "shell", ".zsh": "shell", ".ps1": "powershell",
    ".yml": "yaml", ".yaml": "yaml", ".tf": "terraform", ".hcl": "terraform",
    ".html": "html", ".htm": "html", ".vue": "vue", ".svelte": "svelte", ".erb": "erb",
    ".ejs": "ejs", ".hbs": "handlebars", ".jinja": "jinja", ".j2": "jinja", ".twig": "twig",
    ".sql": "sql", ".json": "json", ".toml": "toml", ".ini": "ini", ".xml": "xml",
    ".gradle": "gradle", ".properties": "properties", ".conf": "conf",
}
LANG_BY_NAME = {"Dockerfile": "dockerfile", "Makefile": "make", "Jenkinsfile": "groovy", "Procfile": "procfile",
                # dependency manifests without a known extension: indexed so the malicious-code checklist sees them
                "go.mod": "gomod", "requirements.txt": "pip-requirements", "Gemfile": "ruby", ".npmrc": "npmrc"}
# Instruction files that coding agents load and follow (AGENTS.md, CLAUDE.md, skills, agent definitions, rules).
# Other Markdown stays out of the index: it is prose, and summarizing it would eat the budget. These files are not prose
# to an agent: they decide what it runs, what it trusts and which tools it may use.
AGENT_DOC = re.compile(r"(^|/)(AGENTS|CLAUDE|GEMINI)(\.local)?\.md$|(^|/)\.github/(copilot-instructions\.md|prompts/[^/]+\.md|"
                       r"instructions/[^/]+\.md)$|(^|/)\.(cursorrules|windsurfrules|clinerules)$|"
                       r"(^|/)\.(claude|agents|cursor|codex|gemini|windsurf|clinerules)/.*\.(md|mdc)$|(^|/)SKILL\.md$", re.I)
# Path hints used as a floor for risk, so a poisoned or wrong summary cannot hide an entry point.
ENTRY_HINT = re.compile(r"(route|controller|handler|api|view|endpoint|middleware|auth|login|session|webhook|upload|admin)", re.I)
# Files that run automatically on install / build / test / commit, or declare dependencies: the usual place for
# malicious code, so a summary that rates them harmless cannot keep them out of review.
MALICE_HINT = re.compile(r"(^|/)(package\.json|setup\.py|setup\.cfg|pyproject\.toml|build\.rs|Makefile|Dockerfile|"
                         r"conftest\.py|[^/]*\.gemspec|build\.gradle(\.kts)?|go\.mod|composer\.json|requirements[^/]*\.txt|Gemfile|\.npmrc|"
                         r"(pre|post)?install[^/]*)$|(^|/)(\.husky|\.githooks|\.github/workflows)/", re.I)
# Paths that usually hold roles, permissions and their checks: reviewed with the privilege-escalation checklist
# even when the summary forgot the "auth" tag.
PRIV_HINT = re.compile(r"(role|perm|privilege|grant|rbac|\bacls?\b|polic|scope|capabilit|entitle|authz)", re.I)
# "<resource>:<action>" as a quoted literal, e.g. "reports:read". Values that only look like it are dropped below.
PERM_LITERAL = r"""["'`]([a-z][a-z0-9_-]{1,40}:[a-z*][a-z0-9_*.-]{0,40})["'`]"""
NOT_PERM_PREFIX = {"http", "https", "mailto", "data", "urn", "file", "ftp", "ws", "wss", "tcp", "udp", "unix", "git",
                   "ssh", "redis", "postgres", "postgresql", "mysql", "mongodb", "sqlite", "javascript", "localhost",
                   "sha1", "sha256", "sha384", "sha512", "md5", "blake2b", "base64", "hex", "utf-8", "text", "image",
                   "application", "node", "npm", "docker", "type", "error", "warning", "info", "debug"}
TEST_PATH = re.compile(r"(^|/)(tests?|spec|specs|__tests__|testdata|fixtures?|mocks?|e2e)/|_test\.go$|\.(test|spec)\.[a-z]+$|"
                       r"(^|/)test_[^/]*\.py$|_test\.py$", re.I)


# ----------------------------------------------------------------------------- utils

def now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def rjson(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def wjson(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False) + "\n", encoding="utf-8")


def git(src: Path, *args: str, check=True) -> str:
    r = subprocess.run(["git", "-C", str(src), *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def target_id(repo: str) -> str:
    return repo.strip("/").replace("/", "__")


def va_version() -> str:
    return (AGENTS / "VERSION").read_text().strip()


def operator_dir(root: Path | None) -> Path:
    return (root or VA_ROOT) / "operator"


def load_config(root: Path | None, repo: str | None = None) -> dict:
    cfg = dict(DEFAULTS)
    path = operator_dir(root) / "va.toml"
    data = tomllib.loads(path.read_text()) if path.exists() else {}
    cfg.update(data.get("defaults", {}))
    cfg["targets"] = data.get("targets", [])
    if repo:
        for t in cfg["targets"]:
            if t.get("repo") == repo:
                cfg.update({k: v for k, v in t.items() if k != "repo"})
    return cfg


def parse_frontmatter(text: str) -> tuple[dict, str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---", 4)
    meta: dict = {}
    for line in text[4:end].splitlines():
        line = line.split(" #", 1)[0].rstrip()
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        v = v.strip()
        if v.startswith("[") and v.endswith("]"):
            meta[k.strip()] = [x.strip().strip("'\"") for x in v[1:-1].split(",") if x.strip()]
        else:
            meta[k.strip()] = v.strip("'\"")
    return meta, text[end + 4:].lstrip("\n")


def load_checklists() -> list[dict]:
    out = []
    for p in sorted((AGENTS / "checklists").glob("*.md")):
        if p.name == "README.md":
            continue
        meta, body = parse_frontmatter(p.read_text(encoding="utf-8"))
        meta["body"] = body.strip()
        meta["file"] = p.name
        out.append(meta)
    return out


def model_notes(model: str, stage: str, root: Path | None) -> str:
    """Lines tagged '- [stage]' from the model profile and operator overrides."""
    notes = []
    for p in (AGENTS / "model-profiles" / f"{model}.md", operator_dir(root) / "overrides.md"):
        if p.exists():
            text = re.sub(r"<!--.*?-->", "", p.read_text(encoding="utf-8"), flags=re.S)
            for line in text.splitlines():
                m = re.match(rf"\s*-\s*\[(?:{stage}|all)\]\s*(.+)", line)
                if m:
                    notes.append("- " + m.group(1).strip())
    return ("\n## Extra rules for this run\n" + "\n".join(notes)) if notes else ""


def lang_of(path: str) -> str | None:
    name = os.path.basename(path)
    if AGENT_DOC.search(path):
        return "agent-instructions"
    if name in LANG_BY_NAME or name.startswith("Dockerfile"):
        return LANG_BY_NAME.get(name, "dockerfile")
    if name.startswith(".env"):
        return "dotenv"
    if re.fullmatch(r"requirements[^/]*\.txt", name):
        return "pip-requirements"
    if re.search(r"(^|/)(\.husky|\.githooks)/[^/.]+$", path):
        return "shell"   # extensionless git hooks run on every commit
    return LANG_BY_EXT.get(os.path.splitext(name)[1].lower())


def excluded(path: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(os.path.basename(path), pat) for pat in patterns)


def is_text(p: Path) -> bool:
    try:
        with p.open("rb") as f:
            return b"\0" not in f.read(8192)
    except OSError:
        return False


def numbered(lines: list[str], start: int) -> str:
    return "\n".join(f"{i:>5} | {l}" for i, l in enumerate(lines, start))


def fill(template: str, **kw) -> str:
    for k, v in kw.items():
        template = template.replace("{{" + k + "}}", str(v))
    return template


def fingerprint(category: str, path: str, line_text: str) -> str:
    norm = re.sub(r"\s+", "", line_text)
    return hashlib.sha256(f"{category}:{path}:{norm}".encode()).hexdigest()[:16]


def extract_json(text: str):
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = dec.raw_decode(text[m.start():])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    raise ValueError("no JSON object in model output")


# ----------------------------------------------------------------------------- run layout

class Run:
    def __init__(self, path: Path):
        self.path = path
        self.meta = rjson(path / "meta.json", {})
        self.queue = rjson(path / "queue.json", {"tasks": {}})

    @property
    def target_dir(self) -> Path:
        return self.path.parent.parent

    @property
    def src(self) -> Path:
        return Path(self.meta["src"])

    @property
    def root(self) -> Path:
        return Path(self.meta["root"])

    def save(self):
        wjson(self.path / "meta.json", self.meta)
        wjson(self.path / "queue.json", self.queue)

    def result(self, tid: str):
        return rjson(self.path / "results" / f"{tid}.json")

    def failed(self, tid: str):
        return rjson(self.path / "failures" / f"{tid}.json")

    def pending(self, stage: str) -> list[dict]:
        return [t for t in self.queue["tasks"].get(stage, [])
                if not (self.path / "results" / f"{t['id']}.json").exists()
                and not (self.path / "failures" / f"{t['id']}.json").exists()]

    def current_stage(self) -> str | None:
        for s in STAGES:
            if s not in self.queue["tasks"] or self.pending(s):
                return s
        return None


def load_index(target_dir: Path) -> dict[str, dict]:
    p = target_dir / "index" / "files.jsonl"
    if not p.exists():
        return {}
    return {r["path"]: r for r in (json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip())}


def save_index(target_dir: Path, index: dict[str, dict]) -> None:
    p = target_dir / "index" / "files.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(index[k], ensure_ascii=False, sort_keys=True) + "\n" for k in sorted(index)),
                 encoding="utf-8")


# ----------------------------------------------------------------------------- tools

def run_tools(src: Path, raw: Path, cfg: dict) -> tuple[dict, list[dict]]:
    """Run deterministic scanners if installed. Returns (status, candidates)."""
    raw.mkdir(parents=True, exist_ok=True)
    status, cands = {}, []

    def avail(b):
        return shutil.which(b) is not None

    # semgrep
    if avail("semgrep"):
        out = raw / "semgrep.json"
        out.unlink(missing_ok=True)   # a stale file from an earlier run must not read as this run's result
        r = subprocess.run(["semgrep", "scan", "--config", cfg["semgrep_config"], "--json", "--quiet",
                            "--metrics=off", "--output", str(out), str(src)], capture_output=True, text=True)
        data = rjson(out, None)
        if data is None:
            status["semgrep"] = f"failed: {r.stderr.strip()[:200]}"
        else:
            status["semgrep"] = "ok"
            for f in data.get("results", []):
                rule = f.get("check_id", "")
                sev = {"ERROR": "high", "WARNING": "medium", "INFO": "low"}.get(f.get("extra", {}).get("severity"), "medium")
                cands.append({
                    "source": "semgrep", "category": map_rule_category(rule),
                    "title": rule.split(".")[-1][:80], "path": os.path.relpath(f["path"], src),
                    "line": f.get("start", {}).get("line", 0), "severity": sev, "confidence": "medium",
                    "attacker": "unknown", "evidence": f.get("extra", {}).get("message", "")[:300], "fix": "",
                })
    else:
        status["semgrep"] = "missing"

    # gitleaks (values are redacted by the tool)
    if avail("gitleaks"):
        out = raw / "gitleaks.json"
        out.unlink(missing_ok=True)   # a stale file from an earlier run must not read as this run's result
        subprocess.run(["gitleaks", "detect", "--source", str(src), "--no-git", "--redact", "--exit-code", "0",
                        "--report-format", "json", "--report-path", str(out)], capture_output=True, text=True)
        data = rjson(out, None)
        status["gitleaks"] = "ok" if data is not None else "failed"
        for f in data or []:
            cands.append({
                "source": "gitleaks", "category": "hardcoded-secret", "title": f"Possible secret: {f.get('RuleID', '')}"[:80],
                "path": f.get("File", ""), "line": f.get("StartLine", 0), "severity": "high", "confidence": "medium",
                "attacker": "unknown", "evidence": f"gitleaks rule {f.get('RuleID')} (value redacted)", "fix": "Remove and rotate the secret.",
            })
    else:
        status["gitleaks"] = "missing"

    # osv-scanner: deterministic, not LLM-triaged (reachability is reported as unknown)
    if avail("osv-scanner"):
        out = raw / "osv.json"
        out.unlink(missing_ok=True)   # a stale file from an earlier run must not read as this run's result
        # --no-ignore: the clone usually sits in a directory the operator repository ignores (work/),
        # and without it osv-scanner skips every lockfile and finds no package sources.
        no_sources = False
        for args in (["scan", "source", "-r", "--no-ignore"], ["-r", "--no-ignore"]):
            r = subprocess.run(["osv-scanner", *args, "--format", "json", str(src)], capture_output=True, text=True)
            if r.stdout.strip().startswith("{"):
                out.write_text(r.stdout)
                break
            no_sources = no_sources or "no package sources found" in (r.stderr + r.stdout).lower()
        data = rjson(out, None)
        status["osv-scanner"] = ("ok" if data is not None else
                                 "no-manifests (no dependency manifest or lockfile found; nothing to check)" if no_sources
                                 else f"failed: {r.stderr.strip()[:200]}")
        for res in (data or {}).get("results", []):
            path = os.path.relpath(res.get("source", {}).get("path", ""), src)
            for pkg in res.get("packages", []):
                name = pkg.get("package", {}).get("name", "")
                ver = pkg.get("package", {}).get("version", "")
                for v in pkg.get("vulnerabilities", []):
                    if str(v.get("id", "")).startswith("MAL-"):
                        # OSV "MAL-" entries are known malicious package versions, not bugs: no reachability question.
                        cands.append({
                            "source": "osv-scanner", "category": "malicious-dependency",
                            "title": f"Known malicious package {name}@{ver}: {v.get('id')}"[:80],
                            "path": path, "line": 0, "severity": "critical", "confidence": "high",
                            "attacker": "code-author", "status": "likely",
                            "evidence": (v.get("summary") or "")[:300],
                            "fix": "Remove the package, rotate secrets on machines that installed it.", "skip_triage": True,
                        })
                        continue
                    sev = str(v.get("database_specific", {}).get("severity", "")).lower()
                    sev = {"moderate": "medium"}.get(sev, sev)
                    cands.append({
                        "source": "osv-scanner", "category": "dep-vuln", "title": f"{name}@{ver}: {v.get('id')}"[:80],
                        "path": path, "line": 0, "severity": sev if sev in SEVERITIES else "medium",
                        "confidence": "high", "attacker": "unknown", "status": "needs_info",
                        "evidence": (v.get("summary") or "")[:300] + " (reachability: unknown)",
                        "fix": "Upgrade to a fixed version.", "skip_triage": True,
                    })
    else:
        status["osv-scanner"] = "missing"
    return status, cands


def map_rule_category(rule: str) -> str:
    r = rule.lower()
    for key, cat in [("sql", "sqli"), ("xss", "xss"), ("ssti", "ssti"), ("template", "ssti"), ("command", "command-injection"),
                     ("exec", "command-injection"), ("ssrf", "ssrf"), ("path", "path-traversal"), ("travers", "path-traversal"),
                     ("deserial", "insecure-deserialization"), ("pickle", "insecure-deserialization"), ("xxe", "xxe"),
                     ("redirect", "open-redirect"), ("csrf", "csrf"), ("cors", "cors"), ("jwt", "authn"), ("secret", "hardcoded-secret"),
                     ("crypto", "weak-crypto"), ("random", "weak-random"), ("github-actions", "ci-injection"), ("docker", "container"),
                     ("terraform", "iac"), ("regex", "redos")]:
        if key in r:
            return cat
    return "other"


# ----------------------------------------------------------------------------- plan

def cmd_plan(a) -> None:
    root = Path(a.root).resolve() if a.root else None
    cfg = load_config(root, a.target)
    src = Path(a.src).resolve()
    tid = target_id(a.target)
    tdir = operator_dir(root) / "targets" / tid
    state = rjson(tdir / "state.json", {"run_count": 0, "suppressed": {}})
    head = git(src, "rev-parse", "HEAD").strip()

    mode = a.mode
    if mode == "auto":
        prev_minor = ".".join(str(state.get("va_version", "")).split(".")[:2])
        cur_minor = ".".join(va_version().split(".")[:2])
        mode = "full" if (not state.get("last_commit") or state["run_count"] % int(cfg["full_every"]) == 0
                          or prev_minor != cur_minor) else "diff"

    run_id = dt.date.today().strftime("%Y%m%d") + "-" + head[:7]
    rdir = tdir / "runs" / run_id
    n = 2
    while rdir.exists():
        rdir = tdir / "runs" / f"{run_id}-{n}"
        n += 1
    rdir.mkdir(parents=True)

    # inventory
    patterns = DEFAULT_EXCLUDE + list(cfg.get("exclude", []))
    files, skipped = {}, {"excluded": 0, "binary": 0, "too_large": 0, "unknown_type": 0}
    for line in git(src, "ls-files", "-s", "-z").split("\0"):
        if not line.strip():
            continue
        meta, path = line.split("\t", 1)
        fmode, blob = meta.split()[:2]
        if fmode == "160000":
            continue
        p = src / path
        if excluded(path, patterns):
            skipped["excluded"] += 1
            continue
        lang = lang_of(path)
        if lang is None:
            skipped["unknown_type"] += 1
            continue
        if not p.is_file() or p.stat().st_size > int(cfg["max_file_bytes"]):
            skipped["too_large"] += 1
            continue
        if not is_text(p):
            skipped["binary"] += 1
            continue
        files[path] = {"blob": blob, "lang": lang}

    index = load_index(tdir)
    changed = sorted(p for p, f in files.items() if index.get(p, {}).get("blob") != f["blob"])
    deleted = sorted(set(index) - set(files))

    # Unchanged files indexed before the malice_suspect field existed (or whose summary failed) are summarized again.
    stale = sorted(p for p in files if p not in changed and index.get(p, {}).get("malice_suspect") is None)
    tasks = [{"id": f"s-{hashlib.sha1(p.encode()).hexdigest()[:10]}", "path": p} for p in changed + stale]

    tool_status, tool_cands = ({}, []) if a.no_tools else run_tools(src, Path(a.work).resolve() / "raw" / tid, cfg)

    run = Run(rdir)
    run.meta = {
        "target": tid, "repo": a.target, "commit": head, "va_version": va_version(),
        "model": a.model or cfg["model"], "escalate_model": cfg.get("escalate_model", ""),
        "mode": mode, "started_at": now(), "src": str(src), "root": str(root or VA_ROOT),
        "prev_run": state.get("last_run"), "prev_commit": state.get("last_commit"),
        "tools": tool_status, "inventory": {"files": len(files), "changed": len(changed), "deleted": len(deleted), "skipped": skipped},
    }
    run.queue = {"files": files, "changed": changed, "deleted": deleted, "tool_candidates": tool_cands,
                 "tasks": {"summarize": tasks}}
    run.save()
    print(rdir)


# ----------------------------------------------------------------------------- stage advance

def advance(run: Run) -> None:
    """Create the next stage's tasks once the current stage is done."""
    cfg = load_config(run.root, run.meta["repo"])
    tasks = run.queue["tasks"]
    if "review" not in tasks and not run.pending("summarize"):
        index = merged_index(run)
        prev_index = load_index(run.target_dir)
        mode = run.meta["mode"]
        changed = set(run.queue["changed"])

        def eff_risk(path):
            r = index[path]
            risk = int(r.get("risk", 0))
            if ENTRY_HINT.search(path):
                risk = max(risk, 2)
            if MALICE_HINT.search(path) or PRIV_HINT.search(path):
                risk = max(risk, 2)
            if r.get("injection_suspect") or r.get("malice_suspect"):
                risk = 3
            if r.get("kind") in {"entry", "ci", "iac"} or r.get("lang") == "agent-instructions":
                risk = max(risk, 2)
            return risk

        cands = [p for p in index if eff_risk(p) >= 1]
        if mode == "diff":
            # Every changed file is reviewed, even risk 0: a malicious change can hide in a file that looks harmless,
            # and the always-on checklists (general, malicious-code) are cheap for such files.
            sel = [p for p in index if p in changed]
            # rotating sweep of high-risk unchanged files, least recently reviewed first
            rest = sorted((p for p in cands if p not in changed and eff_risk(p) >= 2),
                          key=lambda p: (prev_index.get(p, {}).get("reviewed_at") or "", -eff_risk(p)))
            sel += rest[: int(cfg["rotate_per_run"])]
        else:
            sel = cands
        sel = sorted(set(sel), key=lambda p: (-eff_risk(p), p))
        if mode == "diff":
            # The budget only trims the rotation: changed files are always reviewed.
            keep = [p for p in sel if p in changed]
            sel = keep + [p for p in sel if p not in changed][: max(0, int(cfg["review_budget"]) - len(keep))]
        else:
            sel = sel[: int(cfg["review_budget"])]
        run.queue["not_reviewed"] = sorted(set(cands) - set(sel))

        checklists = load_checklists()
        rtasks = []
        for path in sel:
            rec = index[path]
            tags = set(rec.get("tags", []))
            if rec.get("kind") == "entry" or ENTRY_HINT.search(path):
                tags.add("http-input")
            if PRIV_HINT.search(path):
                tags.add("auth")
            if rec.get("lang") == "agent-instructions":
                tags.add("llm")
            chosen = [c["id"] for c in checklists
                      if ("always" in c.get("tags", []) or tags & set(c.get("tags", [])))
                      and ("any" in c.get("langs", ["any"]) or rec["lang"] in c.get("langs", []))]
            nlines = rec.get("lines") or 1
            step = int(cfg["chunk_lines"])
            for start in range(1, nlines + 1, step):
                end = min(nlines, start + step - 1 + int(cfg["chunk_overlap"]))
                rtasks.append({"id": f"r-{hashlib.sha1(f'{path}:{start}'.encode()).hexdigest()[:10]}",
                               "path": path, "start": start, "end": end, "checklists": chosen})
        tasks["review"] = rtasks
        run.save()

    if "review" in tasks and "crosscheck" not in tasks and not run.pending("review"):
        tasks["crosscheck"] = crosscheck_tasks(run, cfg)
        run.save()

    if "crosscheck" in tasks and "triage" not in tasks and not run.pending("crosscheck"):
        state = rjson(run.target_dir / "state.json", {"suppressed": {}})
        suppressed = state.get("suppressed", {})
        cands, seen = [], set()
        allc = list(run.queue.get("tool_candidates", []))
        for t in tasks["review"]:
            for c in (run.result(t["id"]) or {}).get("candidates", []):
                allc.append({**c, "path": t["path"], "source": "llm"})
        allc += crosscheck_merged(run, tasks["crosscheck"])
        for c in allc:
            line_text = line_at(run.src / c["path"], c.get("line", 0)) or c.get("title", "")
            fp = fingerprint(c["category"], c["path"], line_text + ("|" + c["fp_extra"] if c.get("fp_extra") else ""))
            if fp in seen:
                continue
            seen.add(fp)
            c["fingerprint"] = fp
            if c.get("line"):
                enc = enclosing_symbol(source_texts(run).get(c["path"], []), int(c["line"]))
                if enc:
                    c["symbol"] = enc[0]
            if fp in suppressed:
                c["suppressed"] = suppressed[fp]
            cands.append(c)
        wjson(run.path / "candidates.json", cands)
        # Same fingerprint = same code line: reuse the previous verdict instead of paying for triage again.
        prev_run = run.meta.get("prev_run")
        prev = {f["fingerprint"]: f for f in rjson(run.target_dir / "runs" / prev_run / "findings.json", [])
                if not f.get("carried_over") and f.get("triage_model")} if prev_run else {}
        for c in cands:
            pf = prev.get(c["fingerprint"])
            if pf and not c.get("skip_triage") and not (run.path / "results" / f"t-{c['fingerprint']}.json").exists():
                c["reused_triage"] = True
                wjson(run.path / "results" / f"t-{c['fingerprint']}.json",
                      {k: pf.get(k, "") for k in ("status", "severity", "attacker", "fp_reason", "rationale")}
                      | {"_meta": {"model": pf.get("triage_model"), "reused_from": prev_run}})
        wjson(run.path / "candidates.json", cands)
        esc_model, esc_when = cfg.get("escalate_model"), set(cfg.get("escalate_when", []))
        tasks["triage"] = [{"id": f"t-{c['fingerprint']}", "fingerprint": c["fingerprint"],
                            "model": esc_model if esc_model and c.get("severity") in esc_when else None}
                           for c in cands if not c.get("skip_triage") and not c.get("suppressed") and not c.get("reused_triage")]
        run.save()


# ----------------------------------------------------------------------------- crosscheck (definitions vs lists)
#
# A list that classifies permissions ("privileged", "internal", "reserved", "not allowed in custom roles", ...) is often
# written by hand, apart from where the permissions are defined. When a new permission is defined and the list is not
# updated, the missing permission silently gets the permissive treatment. Reviewing one file at a time shows that the list
# exists, not that it is short, so the script does the cross-file part: it collects the permission-like literals defined
# anywhere, finds blocks that list several of them, and hands one block plus the defined items it lacks to a small model.

# A line that opens a new collection (`NAME = [`, `var x = map[...]{`, `PRIVILEGED = frozenset({`), or a one-line
# collection (`NAME = ["a:b", "c:d"]`, `x := []string{"a:b"}`): a list boundary. A call such as `x = f("a:b")` is not.
OPENER = re.compile(r"""[A-Za-z_][\w.]*\s*(?::=|=)\s*(?:[^"'`=]*[\[{(]\s*$|[^"'`=(]*(?:\(\s*)?[\[{])""")
STR_LITERAL = re.compile(r"""["'`]([^"'`\n]{1,80})["'`]""")
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# NAME = "x:y" / NAME Type = "x:y" / NAME := Perm("x:y") / NAME: "x:y", ending at the literal's opening quote
ASSIGN = re.compile(r"""([A-Za-z_][A-Za-z0-9_]*)(?:\s+[A-Za-z_][\w.]*)?\s*(:=|=|:)\s*(?:[A-Za-z_][\w.]*\s*\(\s*)?["'`]$""")
DECL_WORDS = {"export", "const", "var", "let", "final", "static", "public", "private", "protected", "readonly", "val",
              "def", "pub", "internal", "type"}
LIST_NAME = re.compile(r"""([A-Za-z_][A-Za-z0-9_]*)\s*(?::=|=|:|\bin\b)""")


def assigned_name(seg: str) -> tuple[str, str] | None:
    """(name, operator) assigned the literal whose opening quote ends seg, skipping declaration keywords."""
    m, pos = ASSIGN.search(seg), 0
    while m and m.group(1) in DECL_WORDS:
        pos = m.start(1) + len(m.group(1))
        m = ASSIGN.search(seg, pos)
    return (m.group(1), m.group(2)) if m else None


def perm_definitions(run: Run, cfg: dict) -> tuple[dict, dict, dict, set]:
    """(perm -> first "path:line", identifier -> perm, path -> lines, {(path, line)} that define a constant)."""
    pat = re.compile(cfg.get("perm_pattern") or PERM_LITERAL)
    defs, idents, texts, deflines, clash = {}, {}, {}, set(), set()
    for path, f in sorted(run.queue["files"].items()):
        if TEST_PATH.search(path) or f["lang"] in {"dotenv"}:
            continue
        try:
            lines = (run.src / path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        hit = False
        for i, line in enumerate(lines, 1):
            for m in pat.finditer(line):
                v = m.group(1)
                if v.split(":", 1)[0].lower() in NOT_PERM_PREFIX and not cfg.get("perm_pattern"):
                    continue
                hit = True
                defs.setdefault(v, f"{path}:{i}")
                got = assigned_name(line[:m.start() + 1])
                if got:
                    name, op = got
                    if name in clash:
                        pass
                    elif idents.setdefault(name, v) != v:
                        clash.add(name)   # same name, different permission in another scope: do not guess
                    if op != ":":
                        # `NAME = "x:y"` defines a constant. `KEY: "x:y"` may be a property of a classification
                        # object, so it does not make the line a definition.
                        deflines.add((path, i))
        if hit or len(lines) <= 5000:
            texts[path] = lines
    for name in clash:
        # Ambiguous: still marks a line as part of a list, but never counts as "the list has it",
        # so the permissions it might mean stay in the missing set.
        idents[name] = None
    return defs, idents, texts, deflines


def find_lists(defs: dict, idents: dict, texts: dict, deflines: set = frozenset(), gap: int = 2,
               min_items: int = 3) -> list[dict]:
    """Blocks of nearby lines that name >= min_items defined permissions (or their resource names)."""
    resources = {d.split(":", 1)[0] for d in defs}
    out = []
    for path, lines in texts.items():
        if TEST_PATH.search(path):
            continue
        blocks, cur, last = [], None, -99
        for i, line in enumerate(lines, 1):
            perms, res = set(), set()
            for m in STR_LITERAL.finditer(line):
                v = m.group(1)
                if v in defs:
                    perms.add(v)
                elif v.rstrip(":") in resources and len(v.rstrip(":")) >= 3:
                    res.add(v.rstrip(":"))
            amb = set()   # ambiguous names: part of the list, but not known to be any one permission
            for tok in IDENT.findall(line):
                if tok in idents:
                    if idents[tok] is None:
                        amb.add(tok)
                    else:
                        perms.add(idents[tok])
            if OPENER.search(line.split("//", 1)[0].split(" #", 1)[0]):
                last = -99   # two lists side by side are kept apart
            if not perms and not res and not amb:
                continue
            if not (cur and i - last <= gap + 1):
                cur = {"path": path, "start": i, "end": i, "perms": set(), "res": set(), "amb": set(),
                       "nondef": False, "span": {}}
                blocks.append(cur)
            cur["end"] = i
            cur["perms"] |= perms
            cur["res"] |= res
            cur["amb"] |= amb
            for kind, got in (("permission", perms | amb), ("resource", res)):
                if got:   # each kind's own line range, so two lists side by side are shown where they are
                    cur["span"].setdefault(kind, [i, i])[1] = i
            cur["nondef"] |= (path, i) not in deflines
            last = i
        for b in blocks:
            if not b["nondef"]:
                continue   # only `NAME = "x:y"` lines: where the permissions are defined, not a list that sorts them
            for kind, have, n, universe in (("permission", b["perms"], len(b["perms"]) + len(b["amb"]), set(defs)),
                                            ("resource", b["res"], len(b["res"]), resources)):
                missing = sorted(universe - have)
                if n < min_items or not missing:
                    continue
                start, end = b["span"][kind]
                out.append({"path": path, "start": start, "end": end, "kind": kind,
                            "items": sorted(have), "missing": missing})
    return out


def crosscheck_selftest() -> list[str]:
    """Regression checks for list boundaries, on synthetic lines (no target code)."""
    defs = {f"{r}:read": "x" for r in ("aaa", "bbb", "ccc", "ddd", "eee", "fff", "ggg")}
    one = ['    "aaa:read",', '    "bbb:read",', '    "ccc:read",']
    two = ['    "ddd:read",', '    "eee:read",', '    "fff:read",']
    cases = {
        "multi-line lists side by side": ["PRIVILEGED = ["] + one + ["]", "DEFAULT = ["] + two + ["]"],
        "one-line lists side by side": ['PRIVILEGED = ["aaa:read", "bbb:read", "ccc:read"]',
                                        'DEFAULT = ["ddd:read", "eee:read", "fff:read"]'],
        "one-line Go lists side by side": ['privileged := []string{"aaa:read", "bbb:read", "ccc:read"}',
                                           'def := []string{"ddd:read", "eee:read", "fff:read"}'],
        "one-line sets side by side": ['PRIVILEGED = frozenset({"aaa:read", "bbb:read", "ccc:read"})',
                                       'DEFAULT = frozenset({"ddd:read", "eee:read", "fff:read"})'],
    }
    errs = []
    for name, lines in cases.items():
        got = sorted(tuple(b["items"]) for b in find_lists(defs, {}, {"src/x.py": lines}) if b["kind"] == "permission")
        want = [("aaa:read", "bbb:read", "ccc:read"), ("ddd:read", "eee:read", "fff:read")]
        if got != want:
            errs.append(f"crosscheck selftest ({name}): lists {got}, expected {want}")
    calls = ['x = f("aaa:read")', 'y = f("bbb:read")', 'z = f("ccc:read")']
    if len(find_lists(defs, {}, {"src/x.py": calls})) != 1:
        errs.append("crosscheck selftest (calls on nearby lines): expected one block")
    return errs


XC_MISSING_PER_TASK = 80


def crosscheck_tasks(run: Run, cfg: dict) -> list[dict]:
    defs, idents, texts, deflines = perm_definitions(run, cfg)
    if len(defs) < 3:
        run.queue["crosscheck"] = {"definitions": len(defs), "lists": 0, "not_checked": 0}
        return []
    blocks = find_lists(defs, idents, texts, deflines)
    index = merged_index(run)

    def prio(b):
        rec = index.get(b["path"], {})
        hinted = bool(PRIV_HINT.search(b["path"])) or "auth" in (rec.get("tags") or [])
        return (not hinted, -len(b["items"]), b["path"], b["start"])

    blocks.sort(key=prio)
    budget = int(cfg.get("crosscheck_budget", 30))
    over = blocks[budget:]
    run.queue["crosscheck"] = {"definitions": len(defs), "lists": len(blocks), "not_checked": len(over),
                               "not_checked_paths": sorted({b["path"] for b in over})}
    prev_run = run.meta.get("prev_run")
    tasks = []
    for b in blocks[:budget]:
        lines = texts[b["path"]]
        # the same window the prompt shows (list +-15 lines), so a change next to the list is judged again
        # (indentation kept: in Python it decides which branch a line belongs to)
        block_text = "\n".join(l.rstrip() for l in lines[max(0, b["start"] - 16):b["end"] + 15])
        usages = list_usages(texts, b, lines)
        # A long list of missing items is split so every item is judged (one task per part).
        parts = [b["missing"][i:i + XC_MISSING_PER_TASK] for i in range(0, len(b["missing"]), XC_MISSING_PER_TASK)]
        for n, part in enumerate(parts, 1):
            # The key covers the list, the offered items and where the list is used: any change is judged again.
            key = hashlib.sha256(json.dumps([run.meta["va_version"], b["path"], b["kind"], block_text, part,
                                             usages]).encode()).hexdigest()[:16]
            t = {"id": f"c-{key}", **b, "missing": part, "missing_total": len(b["missing"]),
                 "part": f"{n}/{len(parts)}" if len(parts) > 1 else "", "usages": usages,
                 "defined_at": {m: defs.get(m, "") for m in part} if b["kind"] == "permission" else {}}
            # Same list, same items, same usages as last run: reuse the verdict instead of paying again.
            old = run.target_dir / "runs" / prev_run / "results" / f"{t['id']}.json" if prev_run else None
            if old and old.exists() and not (run.path / "results" / f"{t['id']}.json").exists():
                res = rjson(old, {})
                res["_meta"] = {**(res.get("_meta") or {}), "reused_from": prev_run}
                wjson(run.path / "results" / f"{t['id']}.json", res)
            tasks.append(t)
    return tasks


def list_usages(texts: dict, b: dict, lines: list[str]) -> list[str]:
    """Where the list's name is used (so the model can see whether an absent item is allowed or denied)."""
    name = None
    # the line that opens the list is usually just above the first item, else the first item's own line
    for ln in (b["start"] - 1, b["start"] - 2, b["start"] - 3, b["start"]):
        m = LIST_NAME.search(lines[ln - 1]) if 0 < ln <= len(lines) else None
        if m and m.group(1) not in {"case", "return", "if", "for", "var", "const", "let", "true", "false"} \
                and not STR_LITERAL.search(lines[ln - 1][:m.start()]):
            name = m.group(1)
            break
    if not name or len(name) < 3:
        return []
    word = re.compile(rf"\b{re.escape(name)}\b")
    out = []
    for path, ls in texts.items():
        for i, line in enumerate(ls, 1):
            if path == b["path"] and b["start"] - 3 <= i <= b["end"]:
                continue
            if word.search(line):
                # the line before and the two after too: the condition and what it does are often on separate lines
                out.append("\n".join(f"{path}:{j}: {ls[j - 1].rstrip()[:160]}"
                                      for j in range(max(1, i - 1), min(len(ls), i + 2) + 1)))
                if len(out) >= 8:
                    return out
    return out


def crosscheck_merged(run: Run, tasks: list[dict]) -> list[dict]:
    """One candidate per list: the parts of a long list are judged separately and combined here."""
    groups: dict = {}
    for t in tasks:
        groups.setdefault((t["path"], t["start"], t["end"], t["kind"]), []).append(t)
    out = []
    for ts in groups.values():
        rs = [r for r in (run.result(t["id"]) for t in ts) if r and r.get("decides_access") and r.get("missing")]
        if not rs:
            continue
        order = {"yes": 0, "unknown": 1, "no": 2}
        res = {**rs[0], "missing": sorted({m for r in rs for m in r["missing"]}),
               "fail_open": min((r["fail_open"] for r in rs), key=order.get),
               "severity": min((r["severity"] for r in rs), key=SEV_ORDER.get),
               "evidence": " ".join(dict.fromkeys(r["evidence"] for r in rs if r.get("evidence")))}
        out += crosscheck_candidates(ts[0], res)
    return out


def crosscheck_candidates(task: dict, res: dict | None) -> list[dict]:
    if not res or not res.get("decides_access") or not res.get("missing"):
        return []
    sev = res["severity"]
    # Only an omission that falls to the permissive side is an escalation; cap the rest.
    cap = {"yes": "critical", "unknown": "medium", "no": "low"}[res["fail_open"]]
    if SEV_ORDER[sev] < SEV_ORDER[cap]:
        sev = cap
    miss = ", ".join(res["missing"][:20]) + (" …" if len(res["missing"]) > 20 else "")
    return [{
        "category": "authz-list-gap", "path": task["path"], "line": task["start"], "source": "crosscheck",
        "title": f"{task['kind'].capitalize()} list misses {len(res['missing'])} defined item(s)"[:80],
        "severity": sev, "confidence": res["confidence"], "attacker": res["attacker"],
        "evidence": (f"List at lines {task['start']}-{task['end']} ({res['list_purpose']}) lacks: {miss}. "
                     f"Fail-open: {res['fail_open']}. {res['evidence']}")[:700],
        "fix": res["fix"] or "Derive the list from the definitions (or mark each definition) and add a test that every defined item is classified.",
        "usages": task.get("usages") or [],
        # The fingerprint covers the missing items, so a verdict on other items is not reused for these.
        "fp_extra": ",".join(res["missing"]),
    }]


def line_at(p: Path, n: int) -> str:
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[n - 1] if 0 < n <= len(lines) else ""
    except OSError:
        return ""


# ----------------------------------------------------------------------------- symbols and callers
#
# Triage sees ~100 lines around the reported line. When the verdict depends on a check made by the caller (an auth layer
# that runs before, a wrapper that validates the argument), that check is in another file and the small model can only
# guess. The script finds the function that holds the reported line and the places that call it by name, and shows them.
# Name search is not a call graph: same-named functions elsewhere also match, and the prompt says so.

DEF_PATTERNS = [
    re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*[\[(]"),                                       # go
    re.compile(r"^\s*(?:async\s+)?def\s+(?:self\.)?([A-Za-z_]\w*[?!]?)"),                                    # python, ruby
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*[(<]"),  # js, ts, php
    re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?"
               r"(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|[A-Za-z_$][\w$]*\s*=>)"),                           # js arrow
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_]\w*)"),             # rust
    re.compile(r"^\s*(?:(?:public|private|protected|internal|static|final|abstract|override|virtual|async|synchronized|"
               r"readonly|get|set)\s+)*(?:[\w<>\[\],.?]+\s+)?([A-Za-z_$][\w$]*)\s*\([^;]*\)\s*(?::\s*[^{;=]+)?"
               r"(?:throws\s+[\w., ]+)?\s*\{\s*$"),                                                           # java, c#, ts methods
]
NOT_SYMBOL = {"if", "for", "while", "switch", "catch", "return", "else", "new", "function", "do", "try", "with", "elif",
              "match", "case", "when", "using", "lock", "foreach", "sizeof", "typeof", "await", "yield", "select", "go",
              "defer", "constructor"}
# Names too common to search for: they match everywhere and tell triage nothing.
GENERIC_SYMBOL = {"main", "init", "run", "new", "get", "set", "handle", "handler", "string", "error", "close", "open",
                  "read", "write", "start", "stop", "update", "create", "delete", "list", "load", "save", "parse", "call",
                  "apply", "test", "setup", "teardown", "render", "index", "show", "execute", "exec", "do", "process"}
CALLER_SITES = 6        # call sites shown with surrounding lines
CALLER_TESTS = 3        # test lines that mention the function (names only)


CONTROL_WORD = re.compile(r"^\s*\}?\s*(if|for|while|switch|catch|return|else|new|do|try|with|elif|match|case|when|using|"
                          r"lock|foreach|await|yield|select|go|defer|throw|unless|until)\b")


def symbol_at_def(line: str) -> str | None:
    line = line[:400].rstrip()   # long or space-padded lines would make the patterns backtrack
    if CONTROL_WORD.match(line):
        return None
    for pat in DEF_PATTERNS:
        m = pat.match(line)
        if m and m.group(1) not in NOT_SYMBOL:
            return m.group(1)
    return None


def enclosing_symbol(lines: list[str], ln: int, reach: int = 400) -> tuple[str, int] | None:
    """The nearest function definition at or above line `ln` (1-based): (name, line). Heuristic, not a parser."""
    for i in range(min(ln, len(lines)), max(0, ln - reach), -1):
        name = symbol_at_def(lines[i - 1])
        if name:
            return name, i
    return None


def source_texts(run: Run) -> dict[str, list[str]]:
    """Lines of every indexed file of this run, read once per process."""
    if getattr(run, "_texts", None) is None:
        out = {}
        for p in run.queue.get("files", {}):
            try:
                out[p] = (run.src / p).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
        run._texts = out
    return run._texts


def find_callers(texts: dict[str, list[str]], name: str, def_path: str, def_line: int) -> tuple[list[str], int]:
    """Call sites of `name` by name search: (rendered lines, total hits). Tests are listed by line only, after the others."""
    if len(name) < 3 or name.lower() in GENERIC_SYMBOL:
        return [], 0
    pat = re.compile(r"(?<![\w$])" + re.escape(name) + r"\s*\(")
    sites, tests = [], []
    for p in sorted(texts):
        lines = texts[p]
        for i, l in enumerate(lines, 1):
            if (p == def_path and i == def_line) or not pat.search(l) or symbol_at_def(l) == name:
                continue
            (tests if TEST_PATH.search(p) else sites).append((p, i))
    # Callers near the definition first: the guard that matters is usually in the same package.
    d = os.path.dirname(def_path)
    sites.sort(key=lambda x: (x[0] != def_path, os.path.dirname(x[0]) != d, x[0], x[1]))
    out = []
    for p, i in sites[:CALLER_SITES]:
        lines = texts[p]
        enc = enclosing_symbol(lines, i)
        s, e = max(1, i - 3), min(len(lines), i + 1)
        out.append(f"--- {p}:{i}" + (f" (in `{enc[0]}`)" if enc else ""))
        out += [f"{j:>5} | {lines[j - 1][:200]}" for j in range(s, e + 1)]
    if len(sites) > CALLER_SITES:
        out.append(f"... {len(sites) - CALLER_SITES} more call sites not shown")
    for p, i in tests[:CALLER_TESTS]:
        out.append(f"--- test {p}:{i}: {texts[p][i - 1].strip()[:160]}")
    return out, len(sites) + len(tests)


def callers_context(run: Run, path: str, line: int) -> str:
    texts = source_texts(run)
    lines = texts.get(path)
    if not lines or line <= 0:
        return "(not available)"
    enc = enclosing_symbol(lines, line)
    if not enc:
        return "(no function definition found above the reported line)"
    name, at = enc
    shown, total = find_callers(texts, name, path, at)
    head = f"The reported line is inside `{name}` (defined at {path}:{at}). "
    if len(name) < 3 or name.lower() in GENERIC_SYMBOL:
        return head + "The name is too common to search for callers."
    if not shown:
        return head + "No call sites found by name in the indexed files (it may be called through an interface, a route table or reflection)."
    return head + f"Call sites found by name ({total}; same-named functions elsewhere also match):\n" + "\n".join(shown)


# ----------------------------------------------------------------------------- continuity of findings
#
# The fingerprint holds the category and the text of the reported line. A small model that re-reviews unchanged code
# often points at the next line or picks a neighbouring category, so the same fact gets a new fingerprint: it shows up as
# "new" and the old one as "resolved". And a re-review that simply does not report it again is not evidence of a fix.
# The report therefore (1) links a vanished finding to a new one at the same place, and (2) only resolves an LLM finding
# when its file changed or was deleted.

def title_tokens(s: str) -> set[str]:
    s = s.lower()
    toks = {w for w in re.findall(r"[a-z0-9_]{3,}", s)}
    cjk = re.sub(r"[^぀-ヿ一-鿿]", "", s)
    return toks | {cjk[i:i + 2] for i in range(len(cjk) - 1)}


def similar_titles(a: str, b: str) -> float:
    ta, tb = title_tokens(a), title_tokens(b)
    return len(ta & tb) / len(ta | tb) if ta and tb else 0.0


def same_fact(old: dict, new: dict) -> int:
    """How strongly a finding from this run looks like the same fact as an earlier one (0 = not the same)."""
    if old["location"]["path"] != new["location"]["path"]:
        return 0
    d = abs(int(old["location"].get("line") or 0) - int(new["location"].get("line") or 0))
    same_cat = old["category"] == new["category"]
    sim = similar_titles(old.get("title", ""), new.get("title", ""))
    same_sym = bool(old.get("symbol")) and old.get("symbol") == new.get("symbol")
    if d <= 3 and same_cat:
        return 4
    if not same_cat and (d <= 1 or (d <= 3 and same_sym)):
        return 3        # same spot, other category: a category flip is the usual cause
    if same_cat and same_sym:
        return 2 if sim >= 0.15 or d <= 30 else 0
    if same_cat and d <= 15 and sim >= 0.25:
        return 1
    return 0


def continuity_selftest() -> list[str]:
    errs = []
    o = {"category": "command-injection", "title": "option filter compares exact names only",
         "location": {"path": "a.go", "line": 89}}
    cases = [("category flip, same line", {**o, "category": "privilege-escalation", "title": "x"}, True),
             ("next line, other title", {**o, "location": {"path": "a.go", "line": 91}, "title": "short forms pass the filter"}, True),
             ("next line, other category", {**o, "category": "sqli", "location": {"path": "a.go", "line": 90}}, True),
             ("two lines away, other category", {**o, "category": "sqli", "location": {"path": "a.go", "line": 91}}, False),
             ("other file", {**o, "location": {"path": "b.go", "line": 89}}, False),
             ("far, unrelated", {**o, "location": {"path": "a.go", "line": 300}, "title": "sql built by concat"}, False),
             ("same function, same category", {**o, "symbol": "filterOpts", "location": {"path": "a.go", "line": 110}}, False)]
    for name, n, want in cases:
        got = same_fact(o, n) > 0
        if got != want:
            errs.append(f"continuity selftest ({name}): got {got}, expected {want}")
    if same_fact({**o, "symbol": "f"}, {**o, "symbol": "f", "location": {"path": "a.go", "line": 110}}) == 0:
        errs.append("continuity selftest (same symbol): expected a match")
    defs = {"func (s *S) Check(ctx context.Context) error {": "Check", "def authorize(user):": "authorize",
            "export async function load(req) {": "load", "const verify = async (t) => {": "verify",
            "  public boolean canGrant(User u, Role r) {": "canGrant", "} else if (x) {": None, "  return foo(x);": None}
    for line, want in defs.items():
        if symbol_at_def(line) != want:
            errs.append(f"symbol selftest: {line!r} -> {symbol_at_def(line)!r}, expected {want!r}")
    return errs


def merged_index(run: Run) -> dict[str, dict]:
    """Previous index for unchanged files + this run's summaries (cached once summarize is complete)."""
    if getattr(run, "_mi", None) is not None:
        return run._mi
    prev = load_index(run.target_dir)
    files = run.queue["files"]
    out = {}
    by_path = {t["path"]: t["id"] for t in run.queue["tasks"].get("summarize", [])}
    for path, f in files.items():
        if path in by_path:
            res = run.result(by_path[path]) or {"purpose": "(summary failed)", "kind": "other", "tags": [], "risk": 2}
            lines = len((run.src / path).read_text(encoding="utf-8", errors="replace").splitlines())
            out[path] = {"path": path, "blob": f["blob"], "lang": f["lang"], "lines": lines,
                         **{k: res.get(k) for k in ("purpose", "kind", "tags", "entry_points", "sinks", "risk", "injection_suspect", "malice_suspect")},
                         "model": run.meta["model"], "va_version": run.meta["va_version"], "updated": run.path.name,
                         "reviewed_at": prev.get(path, {}).get("reviewed_at")}
        else:
            out[path] = prev[path]
    if not run.pending("summarize"):
        run._mi = out
    return out


# ----------------------------------------------------------------------------- prompts & validation

TEMPLATES = {"summarize": "summarize-file.md", "review": "review-file.md", "crosscheck": "check-list-gap.md",
             "triage": "triage-candidate.md"}


def build_prompt(run: Run, stage: str, task: dict) -> str:
    cfg = load_config(run.root, run.meta["repo"])
    tpl = (AGENTS / "prompts" / "tasks" / TEMPLATES[stage]).read_text(encoding="utf-8")
    model = task.get("model") or run.meta["model"]
    notes = model_notes(model, stage, run.root)
    if stage == "summarize":
        path = task["path"]
        lines = (run.src / path).read_text(encoding="utf-8", errors="replace").splitlines()
        n = int(cfg["summary_lines"])
        note = f"(showing first {n} of {len(lines)} lines)" if len(lines) > n else ""
        return fill(tpl, TAGS=", ".join(TAGS), PATH=path, LANG=run.queue["files"][path]["lang"],
                    CHUNK_NOTE=note, CONTENT="\n".join(lines[:n])) + notes
    if stage == "review":
        index = merged_index(run)
        rec = index[task["path"]]
        lines = (run.src / task["path"]).read_text(encoding="utf-8", errors="replace").splitlines()
        chunk = lines[task["start"] - 1: task["end"]]
        cls = {c["id"]: c for c in load_checklists()}
        chosen = [cls[i] for i in task["checklists"] if i in cls]
        cats = sorted({cat for c in chosen for cat in c.get("categories", [])})
        d = os.path.dirname(task["path"])
        neigh = [f"{p}: {r.get('purpose', '')}" for p, r in index.items() if os.path.dirname(p) == d and p != task["path"]][:8]
        note = f"(lines {task['start']}-{task['end']} of {len(lines)})" if len(lines) > len(chunk) else ""
        return fill(tpl, PATH=task["path"], LANG=rec["lang"],
                    SUMMARY=json.dumps({k: rec.get(k) for k in ("purpose", "kind", "entry_points", "sinks")}, ensure_ascii=False),
                    NEIGHBORS="; ".join(neigh) or "(none)",
                    CHECKLIST="\n\n".join(f"### {c['id']}\n{c['body']}" for c in chosen),
                    CATEGORIES=", ".join(cats), CHUNK_NOTE=note, CONTENT=numbered(chunk, task["start"]),
                    MODEL_NOTES=notes)
    if stage == "crosscheck":
        lines = (run.src / task["path"]).read_text(encoding="utf-8", errors="replace").splitlines()
        s, e = max(1, task["start"] - 15), min(len(lines), task["end"] + 15)
        if e - s > 300:   # a very long list: show its head and tail
            shown = numbered(lines[s - 1:s + 149], s) + "\n  ... |\n" + numbered(lines[e - 150:e], e - 149)
        else:
            shown = numbered(lines[s - 1:e], s)
        missing = "\n".join(f"- {m}" + (f"  (appears at {task['defined_at'][m]})" if task.get("defined_at", {}).get(m) else "")
                            for m in task["missing"])
        if task.get("part"):
            missing += f"\n(part {task['part']} of {task['missing_total']} items; the other parts are checked separately)"
        rec = merged_index(run).get(task["path"], {})
        return fill(tpl, PATH=task["path"], KIND=task["kind"], START=task["start"], END=task["end"],
                    SUMMARY=rec.get("purpose", "(none)"), ITEMS=", ".join(task["items"][:80]), MISSING=missing,
                    USAGES="\n".join(task.get("usages") or []) or "(not found)", CONTENT=shown, MODEL_NOTES=notes)
    # triage
    cands = {c["fingerprint"]: c for c in rjson(run.path / "candidates.json", [])}
    c = cands[task["fingerprint"]]
    lines = (run.src / c["path"]).read_text(encoding="utf-8", errors="replace").splitlines() if (run.src / c["path"]).is_file() else []
    ln = int(c.get("line") or 1)
    s, e = max(1, ln - 60), min(len(lines), ln + 40)
    rec = merged_index(run).get(c["path"], {})
    shown = {k: c.get(k) for k in ("category", "title", "line", "severity", "confidence", "attacker", "evidence", "source")}
    content = numbered(lines[s - 1:e], s)
    if c.get("usages"):   # crosscheck: where the list is used, often in another file
        content += "\n```\n\n## Where the list's name is used (other lines and files)\n```\n" + "\n".join(c["usages"])
    return fill(tpl, CANDIDATE=json.dumps(shown, ensure_ascii=False, indent=1), PATH=c["path"],
                SUMMARY=rec.get("purpose", "(none)"), CONTENT=content, MODEL_NOTES=notes,
                CALLERS=callers_context(run, c["path"], int(c.get("line") or 0)))


def validate(stage: str, obj: dict, task: dict, run: Run) -> dict:
    if stage == "summarize":
        if not isinstance(obj.get("purpose"), str):
            raise ValueError("missing 'purpose' string")
        risk = obj.get("risk", 1)
        malice = obj.get("malice_suspect", False)
        if not isinstance(malice, bool):
            raise ValueError("'malice_suspect' must be a JSON boolean")
        return {
            "purpose": obj["purpose"][:200],
            "kind": obj.get("kind") if obj.get("kind") in KINDS else "other",
            "tags": [t for t in obj.get("tags", []) if t in TAGS],
            "entry_points": [str(x)[:120] for x in obj.get("entry_points", []) or []][:10],
            "sinks": [str(x)[:120] for x in obj.get("sinks", []) or []][:10],
            "risk": max(0, min(3, int(risk))) if str(risk).lstrip("-").isdigit() else 1,
            "injection_suspect": bool(obj.get("injection_suspect", False)),
            "malice_suspect": malice,
        }
    if stage == "review":
        if not isinstance(obj.get("candidates"), list):
            raise ValueError("missing 'candidates' list")
        cls = {c["id"]: c for c in load_checklists()}
        allowed = {cat for i in task["checklists"] if i in cls for cat in cls[i].get("categories", [])}
        out, dropped = [], []
        for c in obj["candidates"]:
            if not isinstance(c, dict):
                continue
            line = c.get("line")
            if c.get("category") not in allowed or not isinstance(line, int) or not task["start"] <= line <= task["end"]:
                dropped.append({"category": c.get("category"), "line": line, "title": c.get("title")})
                continue
            out.append({
                "category": c["category"], "title": str(c.get("title", ""))[:80], "line": line,
                "severity": c.get("severity") if c.get("severity") in SEVERITIES else "medium",
                "confidence": c.get("confidence") if c.get("confidence") in CONFIDENCE else "low",
                "attacker": c.get("attacker") if c.get("attacker") in ATTACKERS else "unknown",
                "evidence": str(c.get("evidence", ""))[:500], "fix": str(c.get("fix", ""))[:300],
            })
        return {"candidates": out, "dropped": dropped}
    if stage == "crosscheck":
        if not isinstance(obj.get("decides_access"), bool):
            raise ValueError("'decides_access' must be a JSON boolean")
        if obj.get("fail_open") not in {"yes", "no", "unknown"}:
            raise ValueError("'fail_open' must be yes, no or unknown")
        given = set(task["missing"])
        missing = obj.get("missing") or []
        if not isinstance(missing, list):
            raise ValueError("'missing' must be a list")
        return {
            "list_purpose": str(obj.get("list_purpose", ""))[:200],
            "decides_access": obj["decides_access"],
            "fail_open": obj["fail_open"],
            "missing": sorted({str(m) for m in missing} & given),   # only items the script offered
            "invented": sorted({str(m) for m in missing} - given)[:20],
            "severity": obj.get("severity") if obj.get("severity") in SEVERITIES else "medium",
            "confidence": obj.get("confidence") if obj.get("confidence") in CONFIDENCE else "low",
            "attacker": obj.get("attacker") if obj.get("attacker") in ATTACKERS else "unknown",
            "evidence": str(obj.get("evidence", ""))[:400], "fix": str(obj.get("fix", ""))[:300],
        }
    if obj.get("status") not in STATUSES:
        raise ValueError(f"'status' must be one of {sorted(STATUSES)}")
    return {
        "status": obj["status"],
        "severity": obj.get("severity") if obj.get("severity") in SEVERITIES else "low",
        "attacker": obj.get("attacker") if obj.get("attacker") in ATTACKERS else "unknown",
        "fp_reason": str(obj.get("fp_reason") or ("unspecified" if obj["status"] == "false_positive" else ""))[:300],
        "rationale": str(obj.get("rationale", ""))[:600],
    }


# ----------------------------------------------------------------------------- runners

def call_model(prompt: str, model: str, cfg: dict, runner: str) -> tuple[str, dict]:
    if runner == "anthropic":
        body = json.dumps({"model": model, "max_tokens": 2000, "messages": [{"role": "user", "content": prompt}]}).encode()
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, headers={
            "x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01", "content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=300) as r:
            data = json.loads(r.read())
        text = "".join(b.get("text", "") for b in data.get("content", []))
        return text, {"usage": data.get("usage", {})}
    if runner == "claude":
        cmd = cfg.get("runner_cmd") or "claude -p --model {model} --output-format json --max-turns 1"
    elif runner.startswith("cmd:"):
        cmd = runner[4:]
    else:
        raise ValueError(f"unknown runner {runner}")
    # Run in an empty directory so no repo CLAUDE.md/AGENTS.md (or target content) is auto-loaded.
    with tempfile.TemporaryDirectory() as empty:
        r = subprocess.run(shlex.split(cmd.replace("{model}", model)), input=prompt, capture_output=True,
                           text=True, cwd=empty, timeout=600)
    if r.returncode != 0:
        raise RuntimeError(f"runner exit {r.returncode}: {r.stderr.strip()[:300]}")
    out = r.stdout
    try:
        env = json.loads(out)
        if isinstance(env, dict) and "result" in env:
            return str(env["result"]), {"cost_usd": env.get("total_cost_usd"), "usage": env.get("usage")}
    except json.JSONDecodeError:
        pass
    return out, {}


def do_task(run: Run, stage: str, task: dict, runner: str) -> str:
    cfg = load_config(run.root, run.meta["repo"])
    model = task.get("model") or run.meta["model"]
    prompt = build_prompt(run, stage, task)
    err = ""
    for attempt in (1, 2):
        p = prompt if not err else prompt + f"\n\nYour previous answer was invalid: {err}\nReturn ONLY the JSON object."
        try:
            text, usage = call_model(p, model, cfg, runner)
            res = validate(stage, extract_json(text), task, run)
            res["_meta"] = {"model": model, "attempts": attempt, **usage}
            wjson(run.path / "results" / f"{task['id']}.json", res)
            return "ok"
        except Exception as e:  # noqa: BLE001 - record and retry once
            err = str(e)[:300]
    wjson(run.path / "failures" / f"{task['id']}.json", {"error": err, "stage": stage, "task": task, "model": model})
    return "failed"


def cmd_exec(a) -> None:
    run = Run(Path(a.run).resolve())
    cfg = load_config(run.root, run.meta["repo"])
    runner = a.runner or cfg["runner"]
    jobs = a.jobs or int(cfg["jobs"])
    while True:
        advance(run)
        stage = run.current_stage()
        if stage is None:
            break
        todo = run.pending(stage)
        print(f"[{stage}] {len(todo)} tasks", file=sys.stderr)
        with cf.ThreadPoolExecutor(max_workers=jobs) as ex:
            res = list(ex.map(lambda t: do_task(run, stage, t, runner), todo))
        print(f"[{stage}] ok={res.count('ok')} failed={res.count('failed')}", file=sys.stderr)
    print("done", file=sys.stderr)


def cmd_next(a) -> None:
    run = Run(Path(a.run).resolve())
    advance(run)
    stage = run.current_stage()
    if stage is None:
        print(json.dumps({"done": True}))
        return
    task = run.pending(stage)[0]
    print(json.dumps({"done": False, "stage": stage, "task_id": task["id"], "remaining": len(run.pending(stage)),
                      "prompt": build_prompt(run, stage, task)}, ensure_ascii=False))


def cmd_submit(a) -> None:
    run = Run(Path(a.run).resolve())
    stage = run.current_stage()
    task = next((t for t in run.queue["tasks"].get(stage, []) if t["id"] == a.task), None)
    if task is None:
        sys.exit(f"task {a.task} is not pending in stage {stage}")
    text = sys.stdin.read() if a.output == "-" else Path(a.output).read_text()
    res = validate(stage, extract_json(text), task, run)
    res["_meta"] = {"model": a.model or run.meta["model"], "attempts": 1, "runner": "manual"}
    wjson(run.path / "results" / f"{task['id']}.json", res)
    print("ok")


# ----------------------------------------------------------------------------- report

def cmd_report(a) -> None:
    run = Run(Path(a.run).resolve())
    advance(run)
    if run.current_stage() is not None:
        sys.exit(f"stage '{run.current_stage()}' still has pending tasks; run exec first")
    tdir = run.target_dir
    state = rjson(tdir / "state.json", {"run_count": 0, "suppressed": {}})
    prev_run = run.meta.get("prev_run")
    prev = {f["fingerprint"]: f for f in rjson(tdir / "runs" / prev_run / "findings.json", [])} if prev_run else {}

    reviewed = {t["path"] for t in run.queue["tasks"].get("review", []) if run.result(t["id"])}
    xc_tasks = run.queue["tasks"].get("crosscheck", [])
    xc_bad = set(run.queue.get("crosscheck", {}).get("not_checked_paths", [])) | {t["path"] for t in xc_tasks if not run.result(t["id"])}
    xc_done = set(run.queue["files"]) - xc_bad if "crosscheck" in run.queue else set()
    findings = []
    for c in rjson(run.path / "candidates.json", []):
        if c.get("suppressed"):
            continue
        tri = run.result(f"t-{c['fingerprint']}") or {}
        f = {
            "fingerprint": c["fingerprint"], "category": c["category"], "title": c.get("title", ""),
            "severity": tri.get("severity", c.get("severity")), "status": tri.get("status", c.get("status", "needs_info")),
            "confidence": c.get("confidence"), "location": {"path": c["path"], "line": c.get("line", 0)},
            "attacker": tri.get("attacker", c.get("attacker", "unknown")), "summary": c.get("title", ""),
            "evidence": c.get("evidence", ""), "rationale": tri.get("rationale", ""), "fix": c.get("fix", ""),
            "source": c.get("source"), "fp_reason": tri.get("fp_reason", ""),
            "first_seen": prev.get(c["fingerprint"], {}).get("first_seen", run.path.name),
            "triage_model": (tri.get("_meta") or {}).get("model"),
        }
        if c.get("symbol"):
            f["symbol"] = c["symbol"]
        findings.append(f)
    # carry over open findings in files that were not re-reviewed this run (diff mode)
    cur = {f["fingerprint"] for f in findings}
    deleted = set(run.queue.get("deleted", []))
    changed = set(run.queue.get("changed", []))
    resolved = []
    def fresh(f):   # a carried finding was not relinked in this run
        return {k: v for k, v in f.items() if k != "previous_fingerprint"}

    relink_pool = [f for f in findings if f["fingerprint"] not in prev and f["status"] != "false_positive"
                   and f.get("source") == "llm"]
    for fp, f in prev.items():
        if fp in cur or f["status"] == "false_positive" or fp in state.get("suppressed", {}):
            continue
        path = f["location"]["path"]
        if f.get("source") == "crosscheck":
            # Resolved only when every list in that file was checked this run (none over budget, none failed).
            if path in deleted or path in xc_done:
                resolved.append(f)
            else:
                findings.append({**fresh(f), "carried_over": True})
            continue
        if path in deleted or f.get("source") in {"semgrep", "gitleaks", "osv-scanner"}:
            resolved.append(f)
            continue
        if path in reviewed:
            # The same fact under a new fingerprint (the model moved a line or switched category): continuing, not new.
            best = max(relink_pool, key=lambda n: same_fact(f, n), default=None)
            if best is not None and same_fact(f, best) > 0:
                relink_pool.remove(best)
                best["first_seen"] = f.get("first_seen", best["first_seen"])
                best["previous_fingerprint"] = fp
                continue
            if path in changed:
                resolved.append(f)     # the code changed and the re-review no longer reports it
                continue
            # Unchanged file, not reported again: a small model's re-review is not evidence of a fix.
            findings.append({**fresh(f), "carried_over": True, "not_reproduced": True})
            continue
        findings.append({**fresh(f), "carried_over": True})
    findings.sort(key=lambda f: (f["status"] == "false_positive", SEV_ORDER.get(f["severity"], 9), f["location"]["path"]))
    wjson(run.path / "findings.json", findings)

    # index + state
    index = merged_index(run)
    for p in reviewed:
        if p in index:
            index[p]["reviewed_at"] = run.path.name
    save_index(tdir, index)
    state.update({"last_commit": run.meta["commit"], "last_run": run.path.name, "run_count": state.get("run_count", 0) + 1,
                  "va_version": run.meta["va_version"]})
    state.setdefault("suppressed", {})
    wjson(tdir / "state.json", state)

    run.meta["finished_at"] = now()
    run.meta["usage"] = usage_totals(run)
    run.save()
    (run.path / "changes.md").write_text(render_changes(run, index), encoding="utf-8")
    (run.path / "report.md").write_text(render_report(run, findings, prev, resolved), encoding="utf-8")
    print(run.path / "report.md")


def usage_totals(run: Run) -> dict:
    tot = {"tasks": 0, "failed": 0, "cost_usd": 0.0}
    for p in (run.path / "results").glob("*.json"):
        meta = rjson(p, {}).get("_meta") or {}
        if meta.get("reused_from"):
            tot["reused"] = tot.get("reused", 0) + 1
            continue
        tot["tasks"] += 1
        tot["cost_usd"] += float((rjson(p, {}).get("_meta") or {}).get("cost_usd") or 0)
    tot["failed"] = len(list((run.path / "failures").glob("*.json")))
    tot["cost_usd"] = round(tot["cost_usd"], 4)
    return tot


def render_changes(run: Run, index: dict) -> str:
    out = [f"# Changes: {run.meta['target']} {str(run.meta.get('prev_commit') or '(first run)')[:7]} → {run.meta['commit'][:7]}", ""]
    if run.meta.get("prev_commit"):
        stat = git(run.src, "diff", "--shortstat", run.meta["prev_commit"], run.meta["commit"], check=False).strip()
        out += [stat or "(diff unavailable: history too shallow?)", ""]
    changed = run.queue.get("changed", [])
    out += [f"## Changed or new files ({len(changed)})", ""]
    for p in changed[:300]:
        r = index.get(p, {})
        out.append(f"- `{p}` [{r.get('kind', '?')}, risk {r.get('risk', '?')}] {r.get('purpose', '')}")
    if len(changed) > 300:
        out.append(f"- … and {len(changed) - 300} more")
    if run.queue.get("deleted"):
        out += ["", f"## Deleted files ({len(run.queue['deleted'])})", ""] + [f"- `{p}`" for p in run.queue["deleted"][:100]]
    return "\n".join(out) + "\n"


def render_malice(run: Run, live: list, hdr: str, row) -> list[str]:
    """Separate verdict on whether the code itself acts against its users (backdoor, exfiltration, ...)."""
    mal = [f for f in live if f["category"] in MALICE_CATEGORIES]
    sus = sorted(p for p, r in load_index(run.target_dir).items() if r.get("malice_suspect"))
    chunks: dict[str, list[bool]] = {}
    for t in run.queue["tasks"].get("review", []):
        if "malicious-code" in t.get("checklists", []):
            chunks.setdefault(t["path"], []).append(bool(run.result(t["id"])))
    reviewed = [p for p, ok in chunks.items() if all(ok)]
    partial = sorted(p for p, ok in chunks.items() if any(ok) and not all(ok))
    out = ["## Malicious-intent check", "",
           "Whether the code itself (its author, a dependency or CI) acts against its users: backdoors, hidden "
           "data exfiltration, credential harvesting, obfuscated payloads, install hooks, suspicious CI, malicious packages.", "",
           f"- Files checked with the malicious-code checklist this run: {len(reviewed)}"
           + (" (diff mode: changed files and the rotation only)" if run.meta["mode"] == "diff" else ""),
           f"- Files only partly checked (some chunks failed): {len(partial)}" + (f" ({', '.join(f'`{p}`' for p in partial[:10])})" if partial else ""),
           f"- Files the index flags as possibly malicious: {len(sus)}",
           "- osv-scanner (known malicious packages): " + run.meta.get("tools", {}).get("osv-scanner", "not run"), ""]
    if mal:
        out += ["**Signs found. Check these by hand before trusting this repository.**", "", hdr] + [row(f) for f in mal]
    elif not reviewed:
        out.append("**No file was checked this run, so this is not evidence that the code is clean.**")
    else:
        out.append("No signs of malicious intent were found in the files checked.")
    if sus:
        out += ["", "Flagged by the index (reviewed with maximum priority):", ""] + [f"- `{p}`" for p in sus]
    return out + [""]


PRIV_CATEGORIES = {"privilege-escalation", "authz-list-gap"}
REPRODUCE = ("in an environment you own, give a test principal only the permission that manages roles; call an API that "
             "needs the missing permission (expect 403); create a role holding it and assign it to the same principal; "
             "call again (200 confirms). Record both status codes and the commit, and keep details private until fixed.")


def render_privilege(run: Run, live: list, hdr: str, row) -> list[str]:
    """Privilege escalation: role/grant checks (review) and permission lists that miss defined permissions (crosscheck)."""
    xc = run.queue.get("crosscheck", {})
    tasks = run.queue["tasks"].get("crosscheck", [])
    done = [t for t in tasks if run.result(t["id"])]
    fs = [f for f in live if f["category"] in PRIV_CATEGORIES]
    out = ["## Privilege-escalation check", "",
           "Whether a principal can grant itself (or others) more than it holds: role creation and assignment checks, "
           "and lists that classify permissions (privileged, internal, reserved, ...) cross-checked against every "
           "permission-like literal defined in the code.", "",
           f"- Permission-like literals found: {xc.get('definitions', 0)}",
           f"- Candidate lists found: {xc.get('lists', 0)} / cross-check tasks done: {len(done)} of {len(tasks)}"
           + (f" ({xc['not_checked']} over budget)" if xc.get("not_checked") else ""), ""]
    if fs:
        out += [hdr] + [row(f) for f in fs] + ["", f"Reproduce each of these by hand, outside VA: {REPRODUCE}"]
    else:
        out.append("No privilege-escalation findings.")
    return out + [""]


def render_report(run: Run, findings: list, prev: dict, resolved: list) -> str:
    m = run.meta
    live = [f for f in findings if f["status"] != "false_positive"]
    new = [f for f in live if f["fingerprint"] not in prev and not f.get("previous_fingerprint")]
    cont = [f for f in live if f["fingerprint"] in prev or f.get("previous_fingerprint")]
    fps = [f for f in findings if f["status"] == "false_positive"]

    def counts(fs):
        return ", ".join(f"{s} {sum(1 for f in fs if f['severity'] == s)}" for s in SEVERITIES if any(f['severity'] == s for f in fs)) or "0"

    def row(f):
        loc = f"{f['location']['path']}:{f['location']['line']}"
        co = (" (not reported again; file unchanged)" if f.get("not_reproduced")
              else " (not re-checked)" if f.get("carried_over") else "")
        if f.get("previous_fingerprint"):
            co += f" (was `{f['previous_fingerprint']}`)"
        return f"| {f['severity']} | {f['status']} | {f['category']} | `{loc}` | {f['title']}{co} | `{f['fingerprint']}` |"

    hdr = "| severity | status | category | location | title | id |\n|---|---|---|---|---|---|"
    out = [f"# Security report: {m['repo']}", "",
           f"- commit `{m['commit'][:12]}` / mode **{m['mode']}** / VA {m['va_version']} / model `{m['model']}`"
           + (f" (escalation `{m['escalate_model']}`)" if m.get("escalate_model") else ""),
           f"- LLM tasks {m['usage']['tasks']} run, {m['usage'].get('reused', 0)} reused, {m['usage']['failed']} failed / cost ≈ ${m['usage']['cost_usd']}", "",
           "## Summary", "", f"- New: {counts(new)}", f"- Continuing: {counts(cont)}", f"- Resolved: {len(resolved)}"
           + (f" / relinked to an earlier finding: {sum(1 for f in live if f.get('previous_fingerprint'))}"
              f" / not reported again in an unchanged file (kept open): {sum(1 for f in live if f.get('not_reproduced'))}"
              if any(f.get("previous_fingerprint") or f.get("not_reproduced") for f in live) else ""),
           f"- Rejected as false positive: {len(fps)}",
           f"- Signs of malicious intent: {len([f for f in live if f['category'] in MALICE_CATEGORIES])}",
           f"- Privilege escalation: {len([f for f in live if f['category'] in PRIV_CATEGORIES])}", ""]
    out += render_malice(run, live, hdr, row)
    out += render_privilege(run, live, hdr, row)
    for title, fs in (("New findings", new), ("Continuing findings", cont)):
        out += [f"## {title}", ""]
        out += ([hdr] + [row(f) for f in fs]) if fs else ["None."]
        out.append("")
        for f in fs:
            if f["severity"] in ("critical", "high", "medium") and not f.get("carried_over"):
                out += [f"### {f['title']} (`{f['fingerprint']}`)", "",
                        f"- **Where**: `{f['location']['path']}:{f['location']['line']}`  **Attacker**: {f['attacker']}",
                        f"- **Evidence**: {f['evidence']}", f"- **Triage**: {f['rationale']}", f"- **Fix**: {f['fix']}"]
                if f["category"] in PRIV_CATEGORIES:
                    out.append(f"- **Reproduce (by hand, outside VA)**: {REPRODUCE}")
                out.append("")
    out += ["## Resolved since last run", ""]
    out += [f"- `{f['fingerprint']}` {f['title']} (`{f['location']['path']}`)" for f in resolved] or ["None."]
    sus = sorted(p for p, r in load_index(run.target_dir).items() if r.get("injection_suspect"))
    if sus:
        out += ["", "## Files that address AI reviewers (possible prompt injection)", "",
                "These files contain text aimed at automated reviewers. They were reviewed with maximum priority; "
                "check them manually too.", ""] + [f"- `{p}`" for p in sus]
    out += ["", "## Not covered", ""]
    inv = m["inventory"]
    low = sum(1 for r in load_index(run.target_dir).values() if int(r.get("risk") or 0) == 0
              and not ENTRY_HINT.search(r["path"]) and r.get("kind") not in {"entry", "ci", "iac"}
              and r.get("lang") != "agent-instructions")
    out.append(f"- Indexed as no security relevance (risk 0, not reviewed by design): {low} files")
    out.append(f"- Skipped files: {json.dumps(inv['skipped'])}")
    nr = run.queue.get("not_reviewed", [])
    out.append(f"- Indexed but not reviewed this run: {len(nr)} files" + (" (diff mode: unchanged files outside the rotation)" if m["mode"] == "diff" else " (review budget reached)" if nr else ""))
    xc = run.queue.get("crosscheck", {})
    if xc.get("not_checked"):
        out.append(f"- Permission lists not cross-checked (crosscheck_budget reached): {xc['not_checked']}")
    for name, st in m.get("tools", {}).items():
        if st != "ok":
            out.append(f"- Tool `{name}`: {st}")
    fails = list((run.path / "failures").glob("*.json"))
    if fails:
        out.append(f"- Failed LLM tasks: {len(fails)}")
        for p in fails[:20]:
            d = rjson(p, {})
            out.append(f"  - {d.get('stage')} `{d.get('task', {}).get('path') or d.get('task', {}).get('fingerprint')}`: {d.get('error', '')[:120]}")
    out += ["", "## How to triage this report", "",
            "Add a fingerprint to `suppressed` in `state.json` with `false_positive`, `accepted_risk`, `wont_fix` or `fixed` to stop re-reporting it. "
            "For false positives, add a one-line reason to `learnings.md` so the retrospective can learn from it.", ""]
    return "\n".join(out)


# ----------------------------------------------------------------------------- stats / validate / targets

def cmd_stats(a) -> None:
    root = Path(a.root).resolve() if a.root else None
    tdirs = [operator_dir(root) / "targets" / target_id(a.target)] if a.target else sorted((operator_dir(root) / "targets").glob("*"))
    per_model: dict = {}
    per_cat: dict = {}
    for tdir in tdirs:
        for rdir in sorted((tdir / "runs").glob("*")):
            for f in rjson(rdir / "findings.json", []):
                if f.get("carried_over"):
                    continue
                key = f.get("triage_model") or "none"
                pm = per_model.setdefault(key, {"total": 0, "false_positive": 0, "confirmed": 0})
                pm["total"] += 1
                pm[f["status"]] = pm.get(f["status"], 0) + 1
                pc = per_cat.setdefault(f"{f.get('source')}:{f['category']}", {"total": 0, "false_positive": 0, "fp_reasons": []})
                pc["total"] += 1
                if f["status"] == "false_positive":
                    pc["false_positive"] += 1
                    pc["fp_reasons"].append(f.get("fp_reason", ""))
            for p in (rdir / "results").glob("r-*.json"):
                d = rjson(p, {})
                key = (d.get("_meta") or {}).get("model", "none")
                pm = per_model.setdefault(key, {"total": 0, "false_positive": 0, "confirmed": 0})
                pm["review_dropped"] = pm.get("review_dropped", 0) + len(d.get("dropped", []))
    for pc in per_cat.values():
        pc["fp_reasons"] = pc["fp_reasons"][-10:]
    print(json.dumps({"targets": [t.name for t in tdirs], "by_triage_model": per_model, "by_source_category": per_cat},
                     ensure_ascii=False, indent=2))


def cmd_validate(a) -> None:
    errs = []
    cats_all = set()
    ids = set()
    for c in load_checklists():
        for k in ("id", "tags", "langs", "categories"):
            if k not in c:
                errs.append(f"{c['file']}: missing '{k}'")
        if c.get("id") in ids:
            errs.append(f"{c['file']}: duplicate id {c.get('id')}")
        ids.add(c.get("id"))
        bad = [t for t in c.get("tags", []) if t not in TAGS and t != "always"]
        if bad:
            errs.append(f"{c['file']}: unknown tags {bad} (add to TAGS in scripts/va.py and checklists/README.md)")
        cats_all |= set(c.get("categories", []))
        if len([l for l in c.get("body", "").splitlines() if l.lstrip().startswith("- ")]) > 10:
            errs.append(f"{c['file']}: more than 10 items; split it")
    need = {"summarize-file.md": ["TAGS", "PATH", "CONTENT"],
            "review-file.md": ["PATH", "CHECKLIST", "CATEGORIES", "CONTENT", "MODEL_NOTES"],
            "check-list-gap.md": ["PATH", "ITEMS", "MISSING", "CONTENT", "MODEL_NOTES"],
            "triage-candidate.md": ["CANDIDATE", "CONTENT", "CALLERS", "MODEL_NOTES"]}
    for name, keys in need.items():
        txt = (AGENTS / "prompts" / "tasks" / name).read_text(encoding="utf-8")
        for k in keys:
            if "{{" + k + "}}" not in txt:
                errs.append(f"prompts/tasks/{name}: missing placeholder {{{{{k}}}}}")
    if not re.fullmatch(r"\d+\.\d+\.\d+", va_version()):
        errs.append(".agents/VERSION is not SemVer")
    errs += crosscheck_selftest()
    errs += continuity_selftest()
    for e in errs:
        print("ERROR", e)
    print(f"{len(ids)} checklists, {len(cats_all)} categories, {len(errs)} errors")
    sys.exit(1 if errs else 0)


def cmd_targets(a) -> None:
    cfg = load_config(Path(a.root).resolve() if a.root else None)
    print(json.dumps([{"repo": t["repo"], "id": target_id(t["repo"]), "ref": t.get("ref", "")}
                      for t in cfg["targets"] if t.get("enabled", True)]))


def cmd_detect(a) -> None:
    """Decide per target whether a scheduled run should audit it: remote HEAD vs state.json last_commit."""
    root = Path(a.root).resolve() if a.root else None
    cfg = load_config(root)
    minor = ".".join(va_version().split(".")[:2])
    out = []
    for t in cfg["targets"]:
        if not t.get("enabled", True):
            continue
        repo, tid, ref = t["repo"], target_id(t["repo"]), t.get("ref", "")
        tdir = operator_dir(root) / "targets" / tid
        state = rjson(tdir / "state.json", {})
        last = state.get("last_commit", "")
        meta = rjson(tdir / "runs" / state.get("last_run", "") / "meta.json", {}) if state.get("last_run") else {}
        url = t.get("url") or f"https://github.com/{repo}"
        try:
            r = subprocess.run(["git", "ls-remote", url, ref or "HEAD"], capture_output=True, text=True, timeout=120,
                               env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
            rc, stdout = r.returncode, r.stdout
        except subprocess.TimeoutExpired:
            rc, stdout = 1, ""
        head = stdout.split()[0] if rc == 0 and stdout.strip() else ""
        failed = meta.get("usage", {}).get("failed") or any(v != "ok" for v in meta.get("tools", {}).values())
        if rc != 0:
            action, reason = "skip", "unreachable"
        elif not head:
            action, reason = "skip", "empty"
        elif not last:
            action, reason = "audit", "first"
        elif head != last:
            action, reason = "audit", "changed"
        elif ".".join(str(state.get("va_version", "")).split(".")[:2]) != minor:
            action, reason = "audit", "va-upgraded"   # plan picks full mode for a MINOR change
        elif failed and meta.get("prev_commit") != head:
            action, reason = "audit", "retry"         # once per commit: the last run had failed tasks or tools
        else:
            action, reason = "skip", "same"
        out.append({"repo": repo, "id": tid, "url": url, "ref": ref, "head": head, "last_commit": last,
                    "action": action, "reason": reason})
    if a.changed:
        print("\n".join(x["repo"] for x in out if x["action"] == "audit"))
    else:
        print(json.dumps(out, indent=1))


def cmd_config(a) -> None:
    cfg = load_config(Path(a.root).resolve() if a.root else None, a.target)
    v = cfg.get(a.key, "")
    print(json.dumps(v) if isinstance(v, (list, dict)) else v)


def main() -> None:
    ap = argparse.ArgumentParser(prog="va.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", help="repository root containing operator/ (default: this repo)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("plan", help="inventory the target and create a run")
    p.add_argument("--target", required=True, help="owner/repo")
    p.add_argument("--src", required=True, help="checked-out target")
    p.add_argument("--mode", default="auto", choices=["auto", "full", "diff"])
    p.add_argument("--model")
    p.add_argument("--work", default="work")
    p.add_argument("--no-tools", action="store_true")
    p.set_defaults(fn=cmd_plan)

    p = sub.add_parser("exec", help="run all LLM tasks with a runner")
    p.add_argument("--run", required=True)
    p.add_argument("--runner", help="claude | anthropic | cmd:'<command reading prompt on stdin>'")
    p.add_argument("--jobs", type=int)
    p.set_defaults(fn=cmd_exec)

    p = sub.add_parser("next", help="print the next task prompt (interactive use)")
    p.add_argument("--run", required=True)
    p.set_defaults(fn=cmd_next)

    p = sub.add_parser("submit", help="submit a task result (interactive use)")
    p.add_argument("--run", required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--output", default="-")
    p.add_argument("--model")
    p.set_defaults(fn=cmd_submit)

    p = sub.add_parser("report", help="build findings, report.md, changes.md, update index and state")
    p.add_argument("--run", required=True)
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("stats", help="aggregate outcomes per model and per check (for the retrospective)")
    p.add_argument("--target")
    p.set_defaults(fn=cmd_stats)

    sub.add_parser("validate", help="check checklists and prompt templates").set_defaults(fn=cmd_validate)
    sub.add_parser("targets", help="list enabled targets as JSON (CI matrix)").set_defaults(fn=cmd_targets)

    p = sub.add_parser("detect", help="per target, audit or skip: remote HEAD vs last audited commit")
    p.add_argument("--changed", action="store_true", help="print only the repos to audit, one per line")
    p.set_defaults(fn=cmd_detect)

    p = sub.add_parser("config", help="print one config value (for CI)")
    p.add_argument("key")
    p.add_argument("--target")
    p.set_defaults(fn=cmd_config)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
