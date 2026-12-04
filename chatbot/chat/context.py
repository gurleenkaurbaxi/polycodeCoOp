"""
Builds the LLM prompt for one chat turn.

The analysis result from api_server (IR graph + AI fix suggestions + source
files + README) is indexed once per conversation (CodeIndex). For every
question we send a compact project overview plus only the code that is
relevant to that question, so the prompt stays inside Groq's per-minute
token budget even for large repositories.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

# Rough character budgets (~3.5 chars per token). Groq's free tier allows
# 8k tokens per minute, so the whole prompt must stay well under that.
OVERVIEW_BUDGET = 6500
README_BUDGET   = 1500
CODE_BUDGET     = 11000
DEAD_LIST_LIMIT = 40
MAX_FN_LINES    = 120

STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "what", "which", "where", "when",
    "does", "how", "why", "who", "are", "is", "was", "can", "could", "should",
    "would", "will", "about", "from", "into", "there", "their", "them", "they",
    "have", "has", "had", "show", "tell", "explain", "give", "list", "all",
    "any", "some", "code", "file", "files", "function", "functions", "class",
    "classes", "method", "methods", "project", "repo", "repository", "work",
    "works", "used", "use", "uses", "call", "calls", "called", "please", "me",
    "you", "your", "my", "our", "its", "it", "do", "in", "of", "to", "a", "an",
    "on", "be", "or", "if", "not", "no", "yes", "than", "then", "also", "more",
    "most", "many", "much", "each", "every", "other", "make", "made", "like",
    "want", "need", "know", "see", "look", "find", "get", "set", "new",
}

DEAD_WORDS = {"unused", "dead", "delete", "remove", "unreachable", "never",
              "uncalled", "cleanup", "clean", "redundant", "safe"}

LANG_WORDS = {"python": "python", "java": "java", "rust": "rust", "ruby": "ruby",
              "golang": "go", "go": "go", "c": "c"}


@dataclass
class Symbol:
    name: str
    kind: str            # "function" | "class"
    file: str            # relative path
    line: int
    end_line: int = 0
    parent: str | None = None
    callers: set = field(default_factory=set)   # "name (file)" strings
    callees: set = field(default_factory=set)
    suggestion: str | None = None

    @property
    def unused(self) -> bool:
        return self.kind == "function" and not self.callers


@dataclass
class SourceFile:
    path: str
    language: str
    content: str

    @property
    def lines(self) -> list[str]:
        return self.content.splitlines()


class CodeIndex:
    def __init__(self, result: dict):
        stats = result.get("stats", {}) or {}
        self.source       = stats.get("source", "unknown")
        self.files_parsed = stats.get("files_parsed", 0)
        self.total_dead   = stats.get("total_findings", 0)
        self.readme       = (result.get("readme") or "").strip()

        self.files: dict[str, SourceFile] = {}
        self._full_to_rel: dict[str, str] = {}
        for s in result.get("sources", []) or []:
            rel = s.get("path") or os.path.basename(s.get("full_path", ""))
            self.files[rel] = SourceFile(rel, s.get("language", ""), s.get("content", ""))
            if s.get("full_path"):
                self._full_to_rel[_norm(s["full_path"])] = rel

        self.symbols: list[Symbol] = []
        self.languages: dict[str, str] = {}   # rel path -> language
        self._build_from_ir(result.get("ir", {}) or {})
        self._attach_suggestions(result.get("suggestions", []) or [])
        self._compute_spans()

    # ── Construction ────────────────────────────────────────────────────────

    def rel(self, path: str) -> str:
        if not path:
            return "unknown"
        n = _norm(path)
        if n in self._full_to_rel:
            return self._full_to_rel[n]
        for full, rel in self._full_to_rel.items():
            if full.endswith("/" + n) or n.endswith("/" + rel.lower()):
                return rel
        return os.path.basename(path.replace("\\", "/"))

    def _build_from_ir(self, ir: dict) -> None:
        by_id: dict[str, Symbol] = {}
        for node in ir.get("nodes", []):
            nt   = node.get("node_type", {}) or {}
            meta = node.get("metadata", {}) or {}
            file = self.rel(meta.get("file_path", ""))
            line = meta.get("line_number", 0) or 0
            if "Module" in nt:
                self.languages.setdefault(file, nt["Module"].get("language", ""))
            elif "Function" in nt:
                fn = nt["Function"]
                sym = Symbol(fn.get("name") or "?", "function", file, line,
                             parent=fn.get("parent_scope"))
                by_id[node["id"]] = sym
                self.symbols.append(sym)
            elif "Class" in nt or "Interface" in nt:
                c = nt.get("Class") or nt.get("Interface")
                sym = Symbol(c.get("name") or "?", "class", file, line)
                by_id[node["id"]] = sym
                self.symbols.append(sym)

        for edge in ir.get("edges", []):
            et = edge.get("edge_type")
            if not (isinstance(et, dict) and "Calls" in et):
                continue
            a, b = by_id.get(edge.get("from")), by_id.get(edge.get("to"))
            if not a or not b or a is b:
                continue
            a.callees.add(f"{b.name} ({b.file})")
            b.callers.add(f"{a.name} ({a.file})")

    def _attach_suggestions(self, suggestions: list) -> None:
        for s in suggestions:
            file, name = self.rel(s.get("file", "")), s.get("function")
            for sym in self.symbols:
                if sym.name == name and sym.file == file:
                    sym.suggestion = s.get("suggestion")
                    break

    def _compute_spans(self) -> None:
        """Approximate each symbol's end line as the line before the next
        symbol in the same file (the IR only stores start lines)."""
        per_file: dict[str, list[Symbol]] = {}
        for sym in self.symbols:
            per_file.setdefault(sym.file, []).append(sym)
        for file, syms in per_file.items():
            src = self.files.get(file)
            total = len(src.lines) if src else 0
            starts = sorted({s.line for s in syms if s.line > 0})
            for sym in syms:
                if sym.kind == "class":
                    later = [s.line for s in syms if s.kind == "class" and s.line > sym.line]
                else:
                    later = [l for l in starts if l > sym.line]
                end = (min(later) - 1) if later else total
                sym.end_line = max(sym.line, min(end, sym.line + MAX_FN_LINES - 1, total or end))

    # ── Prompt pieces ───────────────────────────────────────────────────────

    def overview(self, include_dead_list: bool) -> str:
        fns = [s for s in self.symbols if s.kind == "function"]
        classes = [s for s in self.symbols if s.kind == "class"]
        unused = [s for s in fns if s.unused]
        langs = sorted({l for l in self.languages.values() if l} |
                       {f.language for f in self.files.values() if f.language})
        call_count = sum(len(s.callees) for s in self.symbols)

        out = [
            f"Source analysed: {self.source}",
            f"Languages: {', '.join(langs) or 'unknown'}",
            f"Files parsed: {self.files_parsed}; functions: {len(fns)}; classes/interfaces: "
            f"{len(classes)}; call relationships: {call_count}; functions with no callers "
            f"found (possible dead code): {len(unused)}",
            "",
            "Files and what they define:",
        ]
        used = sum(len(x) for x in out)
        per_file: dict[str, list[Symbol]] = {}
        for s in self.symbols:
            per_file.setdefault(s.file, []).append(s)
        paths = sorted(set(self.files) | set(per_file))
        for path in paths:
            syms = sorted(per_file.get(path, []), key=lambda s: s.line)
            src = self.files.get(path)
            n_lines = len(src.lines) if src else "?"
            lang = (src.language if src else "") or self.languages.get(path, "")
            cls = list(dict.fromkeys(s.name for s in syms if s.kind == "class"))
            fn  = list(dict.fromkeys(s.name for s in syms if s.kind == "function"))
            line = f"- {path} ({lang}, {n_lines} lines)"
            if cls:
                line += f" classes: {', '.join(cls[:10])}{' …' if len(cls) > 10 else ''};"
            if fn:
                line += f" functions: {', '.join(fn[:16])}{' …' if len(fn) > 16 else ''}"
            if used + len(line) > OVERVIEW_BUDGET:
                out.append(f"- … and {len(paths) - paths.index(path)} more files")
                break
            out.append(line)
            used += len(line)

        if include_dead_list and unused:
            out += ["", "Functions with no callers in the analysed code (file:line):"]
            for s in sorted(unused, key=lambda s: (s.file, s.line))[:DEAD_LIST_LIMIT]:
                out.append(f"- {s.name} — {s.file}:{s.line}")
            if len(unused) > DEAD_LIST_LIMIT:
                out.append(f"- … {len(unused) - DEAD_LIST_LIMIT} more")

        if self.readme:
            readme = self.readme[:README_BUDGET]
            out += ["", "README (excerpt):", readme + (" …" if len(self.readme) > README_BUDGET else "")]
        return "\n".join(out)

    def relevant_code(self, question: str) -> str:
        tokens = _tokens(question)
        if not tokens and not self.files:
            return ""

        # Score functions/classes by name match.
        fn_scores: list[tuple[float, Symbol]] = []
        for s in self.symbols:
            name = s.name.lower()
            parts = set(_split_ident(s.name))
            score = 0.0
            for t in tokens:
                if t == name:
                    score += 10
                elif len(t) >= 4 and (t in parts or (len(t) >= 5 and t in name)):
                    score += 3
            if score:
                fn_scores.append((score, s))
        fn_scores.sort(key=lambda x: (-x[0], x[1].file, x[1].line))

        # Score files by path match and content mentions.
        file_scores: list[tuple[float, SourceFile]] = []
        lang_hits = {LANG_WORDS[t] for t in tokens if t in LANG_WORDS}
        for f in self.files.values():
            pl = f.path.lower()
            stem = os.path.splitext(os.path.basename(pl))[0]
            score = 0.0
            for t in tokens:
                if t == stem or t == os.path.basename(pl):
                    score += 10
                elif len(t) >= 3 and t in pl:
                    score += 4
            if f.language in lang_hits:
                score += 3
            content = f.content.lower()
            score += min(3.0, sum(0.3 for t in tokens if len(t) >= 4 and t in content))
            if score >= 4:
                file_scores.append((score, f))
        file_scores.sort(key=lambda x: -x[0])

        parts: list[str] = []
        budget = CODE_BUDGET
        shown_files: set[str] = set()

        def add(block: str) -> bool:
            nonlocal budget
            if len(block) > budget:
                return False
            parts.append(block)
            budget -= len(block)
            return True

        # Whole files that the question clearly points at.
        for score, f in file_scores[:3]:
            if score >= 8 and len(f.content) <= min(budget, 7000):
                if add(f"### File {f.path} ({f.language})\n```{f.language}\n{_numbered(f.lines, 1)}\n```"):
                    shown_files.add(f.path)

        # Matching functions/classes with their call relationships.
        for _, s in fn_scores[:8]:
            src = self.files.get(s.file)
            body = ""
            if src and s.file not in shown_files and s.line > 0:
                body = _numbered(src.lines[s.line - 1:s.end_line], s.line)
            info = [f"### {s.kind} `{s.name}` in {s.file}:{s.line}"]
            if s.parent:
                info.append(f"Defined inside: {s.parent}")
            if s.kind == "function":
                info.append("Called by: " + (", ".join(sorted(s.callers)[:12]) or
                                             "nobody in the analysed code (possible dead code)"))
                info.append("Calls: " + (", ".join(sorted(s.callees)[:12]) or "nothing tracked"))
            if s.suggestion:
                info.append(f"Polycode AI fix suggestion: {s.suggestion[:600]}")
            if body:
                lang = src.language if src else ""
                info.append(f"```{lang}\n{body}\n```")
            if not add("\n".join(info)):
                if not add("\n".join(info[:4])):
                    break

        # General question about a small project: just show everything.
        if not parts:
            total = sum(len(f.content) for f in self.files.values())
            for f in sorted(self.files.values(), key=lambda f: f.path):
                if total > CODE_BUDGET and f.path not in {x.path for _, x in file_scores}:
                    continue
                add(f"### File {f.path} ({f.language})\n```{f.language}\n{_numbered(f.lines, 1)}\n```")

        return "\n\n".join(parts)


# ── Helpers ─────────────────────────────────────────────────────────────────

def _norm(p: str) -> str:
    return p.replace("\\", "/").lower()


def _split_ident(name: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    return [w.lower() for w in re.split(r"[\s_\-.]+", spaced) if w]


def _tokens(text: str) -> list[str]:
    out: list[str] = []
    for raw in re.findall(r"[A-Za-z_][A-Za-z0-9_.\-]*", text):
        raw = raw.strip(".-")
        low = raw.lower()
        if low in STOPWORDS or len(low) < 2:
            continue
        out.append(low)
        # Also match the pieces of snake_case / camelCase / file.ext words.
        for p in _split_ident(raw):
            if p != low and p not in STOPWORDS and len(p) >= 3:
                out.append(p)
    return list(dict.fromkeys(out))


def _numbered(lines: list[str], start: int) -> str:
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    return "\n".join(f"{i:>4} {l}" for i, l in enumerate(lines, start))


SYSTEM_PROMPT = """You are Polycode Assistant, an expert software engineer chatting with a developer about a codebase that Polycode has just analysed.

Polycode parsed the code with Tree-sitter, built a graph of modules, classes, functions and calls, flagged functions that nothing calls as possible dead code, and asked an AI model for fix suggestions on some of them. Below are a project overview and the code relevant to the developer's question.

How to answer:
- Ground every answer in the code and analysis provided. Cite file paths and line numbers (e.g. `python/models.py:84`) when you refer to code; source lines are numbered.
- If the code you need is not included, say so plainly rather than guessing, and suggest asking about the specific function or file by name.
- "No callers found" can be a false positive (entry points, framework callbacks, tests, reflection or dynamic calls, code outside the analysed files). Say so when it matters, e.g. before recommending a deletion.
- Use Markdown: short paragraphs, bullet lists where they help, and fenced code blocks with a language tag. Keep answers focused (usually under 300 words) unless the developer asks for detail.
"""


def build_system_prompt(index: CodeIndex, question: str) -> str:
    q_tokens = set(_tokens(question))
    include_dead = bool(q_tokens & DEAD_WORDS)
    code = index.relevant_code(question)
    prompt = SYSTEM_PROMPT + "\n## Project overview\n" + index.overview(include_dead)
    if code:
        prompt += "\n\n## Code relevant to the question\n" + code
    print(f"[context] prompt {len(prompt)} chars (~{len(prompt)//4} tokens)")
    return prompt
