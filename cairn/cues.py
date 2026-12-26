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
_HEREDOC = re.compile(r"(?<!<)<<-?(?!<)\s*(['\"]?)([A-Za-z_]\w*)\1([^\n]*)\n.*?(?:^[ \t]*\2[ \t]*$|\Z)",
                      re.DOTALL | re.MULTILINE)
_ASSIGN = re.compile(r"[A-Za-z_]\w*=")
_WRAPPERS = {"sudo", "env", "nohup", "time", "command", "exec", "timeout"}
_KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "!", "{"}
# Wrapper options whose value is the next word.
_VALUED = {"sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U", "-r", "-t", "--user", "--group"},
           "env": {"-u", "-C", "--unset", "--chdir"}, "timeout": {"-k", "-s", "--kill-after", "--signal"},
           "exec": {"-a"}, "time": {"-f", "-o"}}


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


def _uncommented(text: str) -> str:
    """The text without its shell comments: `#` where a word would start, outside quotes. An
    apostrophe in one would otherwise read as an open quote and hide every command."""
    out, quote, i = [], "", 0
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'":
            out.append(text[i:i + 2])
            i += 2
            continue
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or text[i - 1] in " \t\n;&|()"):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
            continue
        out.append(c)
        i += 1
    return "".join(out)


def simple_commands(line: str) -> List[str]:
    """The simple commands of a shell line, words joined by one space. A line the shell would
    refuse (an open quote) has none."""
    line = _HEREDOC.sub(lambda m: m.group(3) + "\n", line).replace("\\\n", " ")
    line = _uncommented(line)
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
        while command and (_ASSIGN.match(command[0]) or command[0] in _WRAPPERS | _KEYWORDS):
            wrapper = command.pop(0)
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
