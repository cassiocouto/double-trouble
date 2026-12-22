"""Lê o junit.xml do pytest e mostra as falhas (e os pulados) como anotações.

O GitHub guarda só 10 anotações de erro por passo, então várias falhas vão
juntas numa anotação só (até 30 anotações: erro, aviso e nota).
"""

import sys
import xml.etree.ElementTree as ET

PER_NOTE = 4
MAX_LINES = 12


def esc(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "").replace("\n", "%0A")


def main(path: str) -> None:
    root = ET.parse(path).getroot()  # noqa: S314 (o junit.xml é do nosso pytest, no mesmo job)
    fails = []
    skipped = []
    for case in root.iter("testcase"):
        node = case.find("skipped")
        if node is not None:
            skipped.append(f"{case.get('classname')}::{case.get('name')}: {node.get('message', '')}")
        for kind in ("failure", "error"):
            node = case.find(kind)
            if node is None:
                continue
            body = (node.text or node.get("message") or "").strip().splitlines()
            tail = [line for line in body if line.strip()][-MAX_LINES:]
            name = f"{case.get('classname')}::{case.get('name')}"
            fails.append(name + "\n" + "\n".join("    " + line for line in tail))
    print(f"{len(fails)} falhas, {len(skipped)} pulados")
    if skipped:
        print(f"::notice title={len(skipped)} pulados::{esc(chr(10).join(skipped))}")
    levels = ["error"] * 10 + ["warning"] * 10 + ["notice"] * 9
    for i, level in enumerate(levels):
        chunk = fails[i * PER_NOTE : (i + 1) * PER_NOTE]
        if not chunk:
            break
        title = f"falhas {i * PER_NOTE + 1} a {i * PER_NOTE + len(chunk)} de {len(fails)}"
        print(f"::{level} title={title}::{esc(chr(10).join(chunk))}")


if __name__ == "__main__":
    main(sys.argv[1])
