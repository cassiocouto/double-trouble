"""Lê o junit.xml do pytest e mostra as falhas como anotações do GitHub.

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
    root = ET.parse(path).getroot()
    fails = []
    for case in root.iter("testcase"):
        for kind in ("failure", "error"):
            node = case.find(kind)
            if node is None:
                continue
            body = (node.text or node.get("message") or "").strip().splitlines()
            tail = [line for line in body if line.strip()][-MAX_LINES:]
            name = f"{case.get('classname')}::{case.get('name')}"
            fails.append(name + "\n" + "\n".join("    " + line for line in tail))
    print(f"{len(fails)} falhas")
    levels = ["error"] * 10 + ["warning"] * 10 + ["notice"] * 10
    for i, level in enumerate(levels):
        chunk = fails[i * PER_NOTE : (i + 1) * PER_NOTE]
        if not chunk:
            break
        title = f"falhas {i * PER_NOTE + 1} a {i * PER_NOTE + len(chunk)} de {len(fails)}"
        print(f"::{level} title={title}::{esc(chr(10).join(chunk))}")


if __name__ == "__main__":
    main(sys.argv[1])
