"""Turns markdown-ish text into speakable paragraphs (shared by the Stop hook and the clipboard reader)."""
import re


def clean(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")  # the clipboard's Windows line ends
    # Code blocks, closed by a line holding just the same fence:
    # 1. opened at the end of a line of prose ("Run this: ```bash", "- ```py"),
    text = re.sub(r"(?ms)(`{3,}|~{3,})[\w+.-]*[ \t]*\n.*?^[ \t]*\1[`~]*[ \t]*$", " ", text)
    # 2. opened on a line of its own;
    text = re.sub(r"(?ms)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[`~]*[ \t]*$", " ", text)
    # 3. one left open (a reply cut off inside a block) runs to the end. ``` inside a sentence opens nothing.
    text = re.sub(r"(?ms)^[ \t]*(`{3,}|~{3,})[\w+.-]*[ \t]*\n.*\Z", " ", text)
    text = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("|"))  # tables
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)            # links -> link text
    text = re.sub(r"https?://[^\s`]+", " ", text)                     # bare URLs (not into inline code)

    def basename(m):
        s = m.group(0)
        tail = re.search(r"[.,;:!?)\]'\"]*$", s).group(0)             # keep trailing punctuation
        core = s[:len(s) - len(tail)]
        if re.fullmatch(r"[\d/]+", core):                             # fractions and dates like 1/2
            return s
        parts = [p for p in re.split(r"[\\/]", core) if p]
        # Words joined by a slash (on/off, read/write) are prose, not a path: read both words
        looks_like_path = (re.match(r"[A-Za-z]:|[~.\\/]", core) or "\\" in core
                           or re.search(r"\.[A-Za-z]\w{0,5}$", parts[-1] if parts else ""))
        if not looks_like_path:
            return " ".join(parts) + tail
        return (parts[-1] if parts else "") + tail
    # Drive paths (either slash), UNC paths, and relative paths with / or \
    path_re = r"(?<!\w)[A-Za-z]:[\\/][^\s`]+|\\\\[^\s`]+|(?<![\w\\/])[~.]?[\\/]?[\w.-]+(?:[\\/][\w.-]+)+[\\/]?"
    # Inline code: paths become their file name, long snippets are dropped
    # (a span is closed by the same run of backticks, on its own line: a stray one can't pair with the
    # next span paragraphs later and take everything between)
    text = re.sub(r"(`+)(?!`)([^\n]*?)(?<!`)\1(?!`)",
                  lambda m: "" if len(m.group(2).strip()) > 40 and not re.fullmatch(path_re, m.group(2).strip())
                  else m.group(2).strip(), text)
    text = text.replace("`", "")                                      # an unpaired backtick
    text = re.sub(path_re, basename, text)
    text = text.replace("\\", " ")                                    # leftover backslashes are never spoken
    text = re.sub(r"(?m)^[ \t]*#+[ \t]*", "", text)                    # headers (keeping the blank line above)
    text = re.sub(r"(?m)^\s*([-*_=])(\s*\1){2,}\s*$", "", text)        # horizontal rules
    text = re.sub(r"[\U0001F000-\U0001FAFF☀-➿️‍]", "", text)  # emoji and symbols
    text = re.sub(r"(?m)^\s*([-*+]|\d{1,2}\.)\s+", "\n", text)        # list items become paragraphs (not "2019.")
    text = re.sub(r"(\*\*|__|\*|~~)(.+?)\1", r"\2", text)              # bold / italic
    text = re.sub(r"[→←↔]", ",", text)
    # Dash ranges read as "to", other en/em dashes as a pause
    text = re.sub(r"(\d)\s*[–—]\s*(?=\d)", r"\1 to ", text)
    text = re.sub(r"\s*[–—]\s*", ", ", text)
    # Paragraphs are kept, separated by a blank line, so the player can skip one at a time
    paragraphs = (re.sub(r"\s+", " ", p) for p in re.split(r"\n\s*\n", text))
    paragraphs = (re.sub(r"\s+([.,;:!?])(?=\s|$)", r"\1", p).strip() for p in paragraphs)
    return "\n\n".join(p for p in paragraphs if p)
