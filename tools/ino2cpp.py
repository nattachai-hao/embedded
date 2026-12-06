#!/usr/bin/env python3
"""ino2cpp.py - Arduino-style .ino -> .cpp conversion for PlatformIO builds.

PlatformIO's own converter hoists `async function ...` JS inside the PROGMEM
raw literal as C++ prototypes (it scans string contents), so this tool does
what the Arduino IDE does: blank every string/char literal (raw strings
included) and comments in a scan copy, find top-level function definitions,
and inject prototypes after the top-of-file include block. The output .cpp
keeps the original source byte-for-byte apart from the injected lines.
"""
import re
import sys


def blank_literals_and_comments(text: str) -> str:
    """Return a same-length copy with strings/chars/comments as spaces."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        # raw string literal: R"delim( ... )delim"
        m = re.match(r'R"([^()\\]*)\(', text[i:])
        if m:
            closer = ')' + m.group(1) + '"'
            end = text.find(closer, i)
            if end == -1:
                out.append(text[i:])
                break
            out.append(' ' * (end + len(closer) - i))
            i = end + len(closer)
            continue
        if text[i] == '"' or text[i] == "'":
            quote = text[i]
            j = i + 1
            while j < n:
                if text[j] == '\\':
                    j += 2
                    continue
                if text[j] == quote:
                    j += 1
                    break
                j += 1
            out.append(' ' * (j - i))
            i = j
            continue
        if text.startswith('//', i):
            j = text.find('\n', i)
            j = n if j == -1 else j
            out.append(' ' * (j - i))
            i = j
            continue
        if text.startswith('/*', i):
            j = text.find('*/', i)
            j = n if j == -1 else j + 2
            out.append(' ' * (j - i))
            i = j
            continue
        out.append(text[i])
        i += 1
    return ''.join(out)


def find_prototypes(ino: str) -> list:
    scan = blank_literals_and_comments(ino)
    lines = scan.split('\n')
    depth = 0
    protos = []
    seen = set()
    for line_no, line in enumerate(lines, 1):
        stripped = line.strip()
        before = depth
        depth += line.count('{') - line.count('}')
        if before != 0 or not stripped or '{' not in line:
            continue
        # candidate signature: everything up to the first '{' on the line
        sig = line.split('{', 1)[0].strip()
        if not re.match(r'^[A-Za-z_][\w\s\*&:<>,~]*\w\s*\(', sig):
            continue
        name = re.search(r'(\w+)\s*\(', sig)
        if not name or name.group(1) in {
            'if', 'for', 'while', 'switch', 'do', 'else', 'return', 'sizeof',
        }:
            continue
        if re.match(r'^(struct|class|enum|namespace|union|using|typedef)\b', sig):
            continue
        if sig.rstrip().endswith('='):
            continue
        proto = re.sub(r'\s+', ' ', sig).strip()
        if proto in seen:
            continue
        seen.add(proto)
        protos.append((line_no, proto))
    return protos


def main() -> None:
    src_path, dst_path = sys.argv[1], sys.argv[2]
    with open(src_path, encoding='utf-8') as f:
        ino = f.read()

    protos = find_prototypes(ino)

    header = ['#include <Arduino.h>'] if '#include <Arduino.h>' not in ino else []
    lines = ino.split('\n')
    for line_no, proto in sorted(protos, reverse=True):
        # Arduino-style placement: each prototype goes immediately before its
        # own definition, so user-defined types in signatures are already
        # declared at that point.
        lines[line_no - 1:line_no - 1] = [proto + ';']
    lines[0:0] = header
    with open(dst_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))
    print(f'{len(protos)} prototypes injected, one before each definition')


if __name__ == '__main__':
    main()
