"""Lê o junit.xml do pytest e mostra as falhas (e os pulados) como anotações.

O GitHub guarda só 10 anotações de cada nível por passo, e corta cada uma em
uns 4 KB. Então cada falha vai curta, e os pulados vão agrupados pelo motivo.
"""

import sys
import xml.etree.ElementTree as ET
from collections import defaultdict

MAX_NOTE = 3800
MAX_LINES = 10
MAX_WIDTH = 160


def esc(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "").replace("\n", "%0A")


def notes(level: str, title: str, items: list[str], limit: int) -> int:
    """Junta os itens em até `limit` anotações de MAX_NOTE caracteres. Devolve quantos itens foram."""
    used = sent = 0
    chunk: list[str] = []
    for i, item in enumerate([*items, None]):
        if item is None or (chunk and sum(len(x) + 1 for x in chunk) + len(item) > MAX_NOTE):
            if not chunk or used == limit:
                break
            used += 1
            sent = i
            print(f"::{level} title={title} ({used})::{esc(chr(10).join(chunk))}")
            chunk = []
        if item is not None:
            chunk.append(item[:MAX_NOTE])
    return sent


def main(path: str) -> None:
    root = ET.parse(path).getroot()  # noqa: S314 (o junit.xml é do nosso pytest, no mesmo job)
    fails = []
    skipped: dict[str, list[str]] = defaultdict(list)
    for case in root.iter("testcase"):
        name = f"{case.get('classname')}::{case.get('name')}"
        node = case.find("skipped")
        if node is not None:
            skipped[node.get("message", "")].append(name)
        for kind in ("failure", "error"):
            node = case.find(kind)
            if node is None:
                continue
            body = (node.text or node.get("message") or "").strip().splitlines()
            tail = [line[:MAX_WIDTH] for line in body if line.strip()][-MAX_LINES:]
            fails.append(name + "\n" + "\n".join("    " + line for line in tail))
    total_skipped = sum(len(v) for v in skipped.values())
    print(f"{len(fails)} falhas, {total_skipped} pulados")
    groups = []
    for reason, names in sorted(skipped.items(), key=lambda kv: -len(kv[1])):
        shown = ", ".join(n.split("::", 1)[1] for n in names[:4])
        more = f" e mais {len(names) - 4}" if len(names) > 4 else ""
        groups.append(f"{len(names)}x {reason}\n    {shown}{more}")
    notes("notice", f"{total_skipped} pulados", groups, 3)
    sent = notes("error", f"{len(fails)} falhas", fails, 10)
    notes("warning", f"{len(fails)} falhas, mais", fails[sent:], 10)


if __name__ == "__main__":
    main(sys.argv[1])
