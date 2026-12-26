"""Cues: a memory says in its own text when it applies.

    when-running::`git add -A`         a command that starts like this
    when-running::`pandoc *.docx`      * stands for anything
    when-editing::`*.pml`              a file whose path or name matches

Search answers a question somebody thought to ask. The costly lessons are the ones nobody knew
to look up, so these are matched against what is about to be done: `cairn cue --running CMD` or
`--editing PATH` prints the memories whose moment it is, and a session hook can call that.

A pattern is a shell-style glob over one simple command: a line is split at ; && || | and
newlines, quoted text stays an argument, here-document bodies and comments are dropped, and
leading assignments, shell keywords (do, then, !, {) and wrappers with their options (sudo -u X,
env, nohup, time, timeout N) are skipped, so prose about a
command does not count as running it. The pattern must match from the command's name; more
arguments may follow. Cues live in the body, like links: no table, and they travel with it.
"""

from __future__ import annotations

import re
import shlex
from fnmatch import fnmatchcase
from typing import Dict, List, Mapping, Tuple

CUE_RE = re.compile(r"\bwhen-([a-z]+)::`([^`\n]+)`")
KINDS = ("running", "editing")
# `<<WORD` or `<<-WORD`; any part of WORD may be quoted.
_HEREDOC = re.compile(r"""<<(-?)[ \t]*((?:[^\s;&|<>()'"\\]|\\.|'[^'\n]*'|"[^"\n]*")+)""")
_ASSIGN = re.compile(r"[A-Za-z_]\w*=")
_WRAPPERS = {"sudo", "env", "nohup", "time", "command", "exec", "timeout"}
_KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "!", "{"}
# Wrapper options whose value is the next word.
_VALUED = {"sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U", "-r", "-t",
                    "--user", "--group", "--host", "--prompt", "--close-from", "--chdir", "--chroot",
                    "--command-timeout", "--other-user", "--role", "--type"},
           "env": {"-u", "-C", "--unset", "--chdir"}, "timeout": {"-k", "-s", "--kill-after", "--signal"},
           "exec": {"-a"}, "time": {"-f", "-o", "--format", "--output"}}


def cues_in(body: str) -> List[Tuple[str, str]]:
    """(kind, pattern) for each cue written in the body, unknown kinds included."""
    return [(kind, " ".join(pattern.split())) for kind, pattern in CUE_RE.findall(body)]


def problem(kind: str, pattern: str) -> str:
    """Why a cue can never do its job, or ''."""
    if kind not in KINDS:
        return f"unknown cue 'when-{kind}::' (the cues are when-running:: and when-editing::)"
    if not re.search(r"[A-Za-z0-9]", pattern) or (kind == "running" and pattern.startswith("*")):
        return f"cue when-{kind}::`{pattern}` matches nearly everything"
    return ""


def _bare(text: str) -> str:
    """The text without its comments and here-document bodies. One pass, because each hides the
    others: a `#` or `<<` in quotes is text, and an apostrophe in a comment or a here-document
    opens no quote. `$(` inside double quotes is a command again, up to its `)`."""
    out: List[str] = []
    where = [""]                        # innermost last: "" or "(" for commands, or the open quote
    pending: List[Tuple[str, bool]] = []                # here-documents begun on this line
    i = 0
    while i < len(text):
        c, state = text[i], where[-1]
        step = 1
        if state == "'":
            if c == "'":
                where.pop()
        elif c == "\\":
            step = 2
        elif "((" in text[i:i + 3] and _arithmetic_end(text, i, state):
            end = _arithmetic_end(text, i, state)       # its << is a shift, its lines no commands
            out.append(text[i:end].replace("\n", " "))
            i = end
            continue
        elif text.startswith("$(", i):
            where.append("(")
            step = 2
        elif state == '"':
            if c == '"':
                where.pop()
        elif c in "'\"":
            where.append(c)
        elif c == "(":
            where.append("(")
        elif c == ")":
            if state == "(":
                where.pop()
        elif c == "#" and (i == 0 or text[i - 1] in " \t\n;&|()"):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
            continue
        elif text.startswith("<<<", i):
            step = 3
        elif text.startswith("<<", i):
            found = _HEREDOC.match(text, i)
            if found:
                word = re.sub(r"\\(.)|['\"]", r"\1", found.group(2))
                pending.append((word, bool(found.group(1))))
                i = found.end()                         # like its body, not part of the command
                continue
            step = 2
        elif c == "\n" and pending:
            out.append(c)
            i = _after_heredocs(text, i + 1, pending)
            pending = []
            continue
        out.append(text[i:i + step])
        i += step
    return "".join(out)


def _arithmetic_end(text: str, at: int, state: str) -> int:
    """Where `$((...))`, or outside quotes `((...))`, that starts here ends; 0 when there is none.
    Without a `))` that closes both at once it is a subshell in parentheses, as in bash."""
    if text.startswith("$((", at):
        i = at + 3
    elif state != '"' and text.startswith("((", at):
        i = at + 2
    else:
        return 0
    depth = 0
    while i < len(text):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            if not depth:
                return i + 2 if text.startswith("))", i) else 0
            depth -= 1
        i += 1
    return 0


def _after_heredocs(text: str, at: int, pending: List[Tuple[str, bool]]) -> int:
    """Where the commands go on: after the line that is exactly each word (`<<-`: tabs before it
    allowed), in turn, or at the end of the text when one never comes, as in the shell."""
    for word, dash in pending:
        while at < len(text):
            end = text.find("\n", at)
            line, at = (text[at:], len(text)) if end < 0 else (text[at:end], end + 1)
            if (line.lstrip("\t") if dash else line) == word:
                break
    return at


def simple_commands(line: str) -> List[str]:
    """The simple commands of a shell line, words joined by one space. A line the shell would
    refuse (an open quote) has none."""
    line = _bare(line).replace("\\\n", " ")
    lexer = shlex.shlex(line.replace("\n", " ; "), posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return []
    found: List[List[str]] = [[]]
    for word in words:
        if word and set(word) <= set(";&|()"):
            found.append([])
        else:
            found[-1].append(word)
    out = []
    for command in found:
        while command and (_ASSIGN.match(command[0]) or command[0] in _KEYWORDS
                           or command[0].rsplit("/", 1)[-1] in _WRAPPERS):
            wrapper = command.pop(0).rsplit("/", 1)[-1]
            while wrapper in _WRAPPERS and command and command[0].startswith("-"):
                option = command.pop(0)
                if option in _VALUED.get(wrapper, ()) and command:
                    command.pop(0)
            if wrapper == "timeout" and command and command[0][:1].isdigit():
                command.pop(0)
        if command:
            command[0] = command[0].rsplit("/", 1)[-1] or command[0]
            out.append(" ".join(" ".join(command).split()))
    return out


def matching(memories: Mapping[str, str], *, running: str = "", editing: str = "") -> Dict[str, str]:
    """{key: the pattern that matched}, for the memories whose moment this is."""
    commands = simple_commands(running) if running else []
    path = editing.replace("\\", "/")
    found: Dict[str, str] = {}
    for key in sorted(memories):
        for kind, pattern in cues_in(memories[key]):
            if problem(kind, pattern):
                continue
            if kind == "running":
                hit = any(fnmatchcase(c, pattern) or fnmatchcase(c, pattern + " *") for c in commands)
            else:
                hit = bool(path) and (fnmatchcase(path, pattern) or fnmatchcase(path, "*/" + pattern))
            if hit:
                found.setdefault(key, pattern)
    return found
