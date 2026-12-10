"""Find the comments in source files with per-language tokenizers.

Each scanner walks the file the way its language's lexer does, so a `#` or `//` inside a
string, a template literal, a regular expression literal, a heredoc or a YAML block
scalar is never mistaken for a comment. The scanners know only enough of each grammar
to find comments; they do not validate the file.
"""

from __future__ import annotations

import io
import re
import tokenize
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Literal

Language = Literal["python", "javascript", "go", "hcl", "shell", "yaml"]

SUFFIXES: dict[str, Language] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "javascript",
    ".tsx": "javascript",
    ".mts": "javascript",
    ".cts": "javascript",
    ".go": "go",
    ".tf": "hcl",
    ".tfvars": "hcl",
    ".hcl": "hcl",
    ".sh": "shell",
    ".bash": "shell",
    ".yml": "yaml",
    ".yaml": "yaml",
}
SHELL_SHEBANG = re.compile(
    r"#!\s*(?:/usr/bin/env\s+(?:-S\s+)?)?(?:/usr/local/bin/|/usr/bin/|/bin/)?(?:ba|da|k)?sh\b"
)
JS_REGEX_PRECEDERS = frozenset("(,=:[!&|?{};+-*%<>~^")
JS_EXPRESSION_KEYWORDS = frozenset(
    {
        "return",
        "typeof",
        "instanceof",
        "in",
        "of",
        "new",
        "delete",
        "void",
        "throw",
        "case",
        "do",
        "else",
        "yield",
        "await",
    }
)
GO_DECLARATION = re.compile(r"(?:func|type|var|const|package)\b")
SHELL_WORD_BREAKS = frozenset(" \t\n;&|()<>")
SHELL_HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
HCL_HEREDOC = re.compile(r"<<(-?)([A-Za-z_][A-Za-z0-9_]*)[ \t]*$")
YAML_BLOCK_SCALAR = re.compile(r"(?:^\s*|:\s+|(?:^|\s)-\s+)[|>][0-9+-]*$")
YAML_QUOTE_OPENERS = frozenset(":-[{,?")


@dataclass(frozen=True)
class Comment:
    """One comment in a source file.

    Attributes:
        start: The 1-based line the comment starts on.
        end: The 1-based line the comment ends on.
        offset: The character offset of the comment's first character.
        stop: The character offset just past the comment.
        text: The comment exactly as written, markers included.
        body: The comment's words, with markers and surrounding whitespace removed.
        doc: True for documentation comments: TSDoc and JSDoc `/** */` blocks and Go
            doc comments on top-level declarations.

    """

    start: int
    end: int
    offset: int
    stop: int
    text: str
    body: str
    doc: bool = False


def language_of(path: PurePosixPath, text: str) -> Language | None:
    """Pick the scanner for a file by its suffix, or by a shell shebang.

    Args:
        path: The file, relative to the repository root.
        text: The file's contents.

    Returns:
        The language, or None when no scanner applies.

    """
    language = SUFFIXES.get(path.suffix.lower())
    if language is not None:
        return language
    if not path.suffix and SHELL_SHEBANG.match(text.split("\n", 1)[0]):
        return "shell"
    return None


def line_starts(text: str) -> list[int]:
    """Index the character offset each line starts at.

    Args:
        text: The file's contents.

    Returns:
        The offset of every line's first character, line 1 first.

    """
    return [0, *(match.end() for match in re.finditer("\n", text))]


def line_at(starts: list[int], offset: int) -> int:
    """Convert a character offset to a 1-based line number.

    Args:
        starts: The offsets from `line_starts`.
        offset: A character offset into the file.

    Returns:
        The line the offset falls on.

    """
    low, high = 0, len(starts) - 1
    while low < high:
        middle = (low + high + 1) // 2
        if starts[middle] <= offset:
            low = middle
        else:
            high = middle - 1
    return low + 1


def make_comment(
    text: str,
    starts: list[int],
    offset: int,
    stop: int,
    body: str,
    *,
    doc: bool = False,
) -> Comment:
    """Build a comment from its span in the file.

    Args:
        text: The file's contents.
        starts: The offsets from `line_starts`.
        offset: The offset of the comment's first character.
        stop: The offset just past the comment.
        body: The comment's words without markers.
        doc: Whether the comment documents a declaration.

    Returns:
        The comment.

    """
    return Comment(
        start=line_at(starts, offset),
        end=line_at(starts, max(offset, stop - 1)),
        offset=offset,
        stop=stop,
        text=text[offset:stop],
        body=body.strip(),
        doc=doc,
    )


def python_comments(text: str) -> list[Comment]:
    """Find the comments in Python source with the standard library tokenizer.

    Docstrings are string tokens, so they are never reported.

    Args:
        text: The file's contents.

    Returns:
        The comments in file order, or none when the file does not tokenize.

    """
    starts = line_starts(text)
    comments: list[Comment] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type != tokenize.COMMENT:
                continue
            row, column = token.start
            offset = starts[row - 1] + column
            comments.append(
                make_comment(
                    text, starts, offset, offset + len(token.string), token.string[1:]
                )
            )
    except (tokenize.TokenError, SyntaxError):
        return []
    return comments


def skip_quoted(text: str, index: int, quote: str, *, multiline: bool) -> int:
    """Skip a quoted literal with backslash escapes.

    Args:
        text: The file's contents.
        index: The offset of the opening quote.
        quote: The quote character.
        multiline: Whether a newline may appear inside the literal.

    Returns:
        The offset just past the closing quote, or of the newline that ends an
        unterminated single-line literal.

    """
    position = index + 1
    while position < len(text):
        character = text[position]
        if character == "\\":
            position += 2
            continue
        if character == quote:
            return position + 1
        if character == "\n" and not multiline:
            return position
        position += 1
    return len(text)


def block_comment(text: str, starts: list[int], index: int) -> tuple[Comment, int]:
    """Read a `/* */` comment.

    Args:
        text: The file's contents.
        starts: The offsets from `line_starts`.
        index: The offset of the opening `/*`.

    Returns:
        The comment and the offset just past it.

    """
    close = text.find("*/", index + 2)
    stop = len(text) if close < 0 else close + 2
    inner = text[index + 2 : stop - 2 if close >= 0 else stop]
    doc = text.startswith("/**", index) and not text.startswith("/**/", index)
    body = "\n".join(line.strip().lstrip("*").strip() for line in inner.split("\n"))
    return make_comment(text, starts, index, stop, body, doc=doc), stop


def line_comment(
    text: str, starts: list[int], index: int, marker: str
) -> tuple[Comment, int]:
    """Read a comment that runs to the end of the line.

    Args:
        text: The file's contents.
        starts: The offsets from `line_starts`.
        index: The offset of the comment marker.
        marker: The marker, `#` or `//`.

    Returns:
        The comment and the offset of the newline that ends it.

    """
    newline = text.find("\n", index)
    stop = len(text) if newline < 0 else newline
    body = text[index + len(marker) : stop]
    if marker == "//":
        body = body.lstrip("/")
    return make_comment(text, starts, index, stop, body), stop


class JavaScriptScanner:
    """Find the comments in JavaScript and TypeScript, aware of every literal form.

    Attributes:
        text: The file's contents.
        starts: The offsets from `line_starts`.
        comments: The comments found so far.

    """

    def __init__(self, text: str) -> None:
        """Prepare to scan a file.

        Args:
            text: The file's contents.

        """
        self.text = text
        self.starts = line_starts(text)
        self.comments: list[Comment] = []

    def regex_allowed(self, previous: str) -> bool:
        """Tell whether a `/` after the previous token starts a regular expression.

        Args:
            previous: The previous significant token, or empty at the start.

        Returns:
            True when an expression may start here, so `/` opens a regex literal.

        """
        return (
            not previous
            or previous in JS_REGEX_PRECEDERS
            or previous in JS_EXPRESSION_KEYWORDS
        )

    def skip_regex(self, index: int) -> int:
        """Skip a regular expression literal and its flags.

        Args:
            index: The offset of the opening `/`.

        Returns:
            The offset just past the literal.

        """
        text = self.text
        position = index + 1
        in_class = False
        while position < len(text) and text[position] != "\n":
            character = text[position]
            if character == "\\":
                position += 2
                continue
            if character == "[":
                in_class = True
            elif character == "]":
                in_class = False
            elif character == "/" and not in_class:
                position += 1
                break
            position += 1
        while position < len(text) and (
            text[position].isalnum() or text[position] == "_"
        ):
            position += 1
        return position

    def skip_template(self, index: int) -> int:
        """Skip a template literal, scanning each `${}` substitution as code.

        Args:
            index: The offset of the opening backtick.

        Returns:
            The offset just past the closing backtick.

        """
        text = self.text
        position = index + 1
        while position < len(text):
            character = text[position]
            if character == "\\":
                position += 2
                continue
            if character == "`":
                return position + 1
            if text.startswith("${", position):
                position = self.scan(position + 2, closing="}")
                continue
            position += 1
        return len(text)

    def scan(self, index: int = 0, closing: str | None = None) -> int:
        """Scan code, recording comments, until the end or an unmatched closer.

        Args:
            index: The offset to start at.
            closing: The `}` that ends a template substitution, or None at top level.

        Returns:
            The offset just past the closer, or the end of the file.

        """
        text = self.text
        previous = ""
        depth = 0
        position = index
        while position < len(text):
            character = text[position]
            if character in " \t\r\n":
                position += 1
            elif text.startswith("//", position):
                comment, position = line_comment(text, self.starts, position, "//")
                self.comments.append(comment)
            elif text.startswith("/*", position):
                comment, position = block_comment(text, self.starts, position)
                self.comments.append(comment)
            elif character in "'\"":
                position = skip_quoted(text, position, character, multiline=False)
                previous = "string"
            elif character == "`":
                position = self.skip_template(position)
                previous = "string"
            elif character == "/" and self.regex_allowed(previous):
                position = self.skip_regex(position)
                previous = "regex"
            elif character.isalnum() or character in "_$":
                end = position
                while end < len(text) and (text[end].isalnum() or text[end] in "_$"):
                    end += 1
                previous = text[position:end]
                position = end
            else:
                if character == "{":
                    depth += 1
                elif character == "}":
                    if closing is not None and depth == 0:
                        return position + 1
                    depth -= 1
                previous = character
                position += 1
        return len(text)


def javascript_comments(text: str) -> list[Comment]:
    """Find the comments in JavaScript or TypeScript.

    Args:
        text: The file's contents.

    Returns:
        The comments in file order; `/** */` blocks are marked as documentation.

    """
    scanner = JavaScriptScanner(text)
    scanner.scan()
    return scanner.comments


def go_comments(text: str) -> list[Comment]:
    """Find the comments in Go, marking doc comments on top-level declarations.

    Args:
        text: The file's contents.

    Returns:
        The comments in file order.

    """
    starts = line_starts(text)
    found: list[Comment] = []
    position = 0
    while position < len(text):
        character = text[position]
        if text.startswith("//", position):
            comment, position = line_comment(text, starts, position, "//")
            found.append(comment)
        elif text.startswith("/*", position):
            comment, position = block_comment(text, starts, position)
            found.append(replace(comment, doc=False))
        elif character in "\"'":
            position = skip_quoted(text, position, character, multiline=False)
        elif character == "`":
            close = text.find("`", position + 1)
            position = len(text) if close < 0 else close + 1
        else:
            position += 1
    return mark_go_doc(text, found)


def mark_go_doc(text: str, found: list[Comment]) -> list[Comment]:
    """Mark the comment groups that sit directly above a top-level declaration.

    Args:
        text: The file's contents.
        found: The comments, in file order.

    Returns:
        The same comments, with each doc comment's `doc` set.

    """
    lines = text.split("\n")
    full_line = {
        comment.start
        for comment in found
        if lines[comment.start - 1].strip().startswith(("//", "/*"))
    }
    documented: set[int] = set()
    for comment in found:
        if comment.start not in full_line:
            continue
        following = comment.end
        while following + 1 in full_line:
            following += 1
        if following < len(lines) and GO_DECLARATION.match(lines[following]):
            documented.update(range(comment.start, following + 1))
    return [replace(comment, doc=comment.start in documented) for comment in found]


def skip_hcl_string(text: str, index: int) -> int:
    """Skip an HCL quoted string, including nested `${}` and `%{}` templates.

    Args:
        text: The file's contents.
        index: The offset of the opening quote.

    Returns:
        The offset just past the closing quote.

    """
    position = index + 1
    depth = 0
    while position < len(text):
        character = text[position]
        if character == "\\":
            position += 2
            continue
        if depth == 0 and character == '"':
            return position + 1
        if depth == 0 and character == "\n":
            return position
        if text.startswith(("${", "%{"), position):
            depth += 1
            position += 2
            continue
        if depth > 0 and character == '"':
            position = skip_hcl_string(text, position)
            continue
        if depth > 0 and character == "{":
            depth += 1
        elif depth > 0 and character == "}":
            depth -= 1
        position += 1
    return len(text)


def skip_heredoc_body(text: str, index: int, delimiter: str, *, indented: bool) -> int:
    """Skip a heredoc body up to and including its closing delimiter line.

    Args:
        text: The file's contents.
        index: The offset of the first character of the body.
        delimiter: The word that closes the heredoc.
        indented: Whether leading whitespace before the delimiter is allowed.

    Returns:
        The offset just past the delimiter line.

    """
    position = index
    while position < len(text):
        newline = text.find("\n", position)
        end = len(text) if newline < 0 else newline
        line = text[position:end]
        if (line.strip() if indented else line.rstrip("\r")) == delimiter:
            return end
        position = end + 1
    return len(text)


def hcl_comments(text: str) -> list[Comment]:
    """Find the `#`, `//` and `/* */` comments in HCL.

    Args:
        text: The file's contents.

    Returns:
        The comments in file order.

    """
    starts = line_starts(text)
    found: list[Comment] = []
    position = 0
    while position < len(text):
        character = text[position]
        if character == "#":
            comment, position = line_comment(text, starts, position, "#")
            found.append(comment)
        elif text.startswith("//", position):
            comment, position = line_comment(text, starts, position, "//")
            found.append(comment)
        elif text.startswith("/*", position):
            comment, position = block_comment(text, starts, position)
            found.append(replace(comment, doc=False))
        elif character == '"':
            position = skip_hcl_string(text, position)
        elif text.startswith("<<", position):
            newline = text.find("\n", position)
            end = len(text) if newline < 0 else newline
            match = HCL_HEREDOC.match(text, position, end)
            if match is None:
                position += 2
                continue
            position = skip_heredoc_body(
                text, end + 1, match.group(2), indented=bool(match.group(1))
            )
        else:
            position += 1
    return found


def skip_shell_braces(text: str, index: int) -> int:
    """Skip a `${...}` parameter expansion, in which `#` is an operator.

    Args:
        text: The file's contents.
        index: The offset of the `$`.

    Returns:
        The offset just past the closing brace.

    """
    depth = 0
    position = index + 1
    while position < len(text):
        character = text[position]
        if character == "\\":
            position += 2
            continue
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return position + 1
        position += 1
    return len(text)


def shell_comments(text: str) -> list[Comment]:
    """Find the comments in a shell script, skipping quotes and heredoc bodies.

    A shebang on line 1 is not reported.

    Args:
        text: The file's contents.

    Returns:
        The comments in file order.

    """
    starts = line_starts(text)
    found: list[Comment] = []
    pending: list[tuple[str, bool]] = []
    position = 0
    if text.startswith("#!"):
        newline = text.find("\n")
        position = len(text) if newline < 0 else newline
    while position < len(text):
        character = text[position]
        if character == "\n":
            position += 1
            for delimiter, indented in pending:
                position = skip_heredoc_body(
                    text, position, delimiter, indented=indented
                )
                position = min(position + 1, len(text))
            pending = []
        elif character == "\\":
            position += 2
        elif character == "'":
            close = text.find("'", position + 1)
            position = len(text) if close < 0 else close + 1
        elif text.startswith("$'", position):
            position = skip_quoted(text, position + 1, "'", multiline=True)
        elif character == '"':
            position = skip_quoted(text, position, '"', multiline=True)
        elif text.startswith("${", position):
            position = skip_shell_braces(text, position)
        elif text.startswith("$#", position):
            position += 2
        elif character == "#" and (
            position == 0 or text[position - 1] in SHELL_WORD_BREAKS
        ):
            comment, position = line_comment(text, starts, position, "#")
            found.append(comment)
        elif text.startswith("<<", position) and not text.startswith("<<<", position):
            match = SHELL_HEREDOC.match(text, position)
            if match is None:
                position += 2
                continue
            pending.append((match.group(3), bool(match.group(1))))
            position = match.end()
        else:
            position += 1
    return found


def yaml_comments(text: str) -> list[Comment]:
    """Find the comments in YAML, skipping quoted scalars and block scalar bodies.

    Args:
        text: The file's contents.

    Returns:
        The comments in file order.

    """
    starts = line_starts(text)
    found: list[Comment] = []
    block_indent: int | None = None
    quote: str | None = None
    for number, line in enumerate(text.split("\n"), start=1):
        offset = starts[number - 1]
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if block_indent is not None:
            if not stripped or indent > block_indent:
                continue
            block_indent = None
        position = 0
        previous = ""
        comment_at: int | None = None
        while position < len(line):
            character = line[position]
            if quote is not None:
                if quote == "'" and line.startswith("''", position):
                    position += 2
                    continue
                if quote == '"' and character == "\\":
                    position += 2
                    continue
                if character == quote:
                    quote = None
                position += 1
                previous = "scalar"
                continue
            if character == "#" and (position == 0 or line[position - 1] in " \t"):
                found.append(
                    make_comment(
                        text,
                        starts,
                        offset + position,
                        offset + len(line),
                        line[position + 1 :],
                    )
                )
                comment_at = position
                break
            if character in "'\"" and (not previous or previous in YAML_QUOTE_OPENERS):
                quote = character
                position += 1
                continue
            if character not in " \t":
                previous = character
            position += 1
        content = line[:comment_at] if comment_at is not None else line
        if quote is None and YAML_BLOCK_SCALAR.search(content.rstrip()):
            block_indent = indent
    return found


def find_comments(language: Language, text: str) -> list[Comment]:
    """Find the comments in a file with its language's scanner.

    Args:
        language: The file's language.
        text: The file's contents.

    Returns:
        The comments in file order.

    """
    scanners = {
        "python": python_comments,
        "javascript": javascript_comments,
        "go": go_comments,
        "hcl": hcl_comments,
        "shell": shell_comments,
        "yaml": yaml_comments,
    }
    return scanners[language](text)
