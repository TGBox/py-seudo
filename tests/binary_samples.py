"""Erzeugt kleine .msg-, PDF- und Auftragsdateien mit erfundenen Daten fuer die Tests."""
from __future__ import annotations

import struct
from typing import Dict, List, Union

Tree = Dict[str, Union[bytes, "Tree"]]
_FREE, _END, _FATSECT, _NONE = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD, 0xFFFFFFFF


def build_ole(tree: Tree) -> bytes:
    """Minimaler OLE-Container (Compound File, Version 3)."""
    entries: List[dict] = [{"name": "Root Entry", "type": 5, "child": _NONE, "left": _NONE, "right": _NONE}]
    mini, minifat, sectors, fat = bytearray(), [], [], []

    def chain(data: bytes) -> int:
        start = len(sectors)
        blocks = [data[i:i + 512].ljust(512, b"\0") for i in range(0, len(data), 512)]
        for i, block in enumerate(blocks):
            sectors.append(block)
            fat.append(start + i + 1 if i < len(blocks) - 1 else _END)
        return start

    def add(parent: int, node: Tree) -> None:
        ids = []
        for name, value in sorted(node.items(), key=lambda kv: (len(kv[0]), kv[0].upper())):
            idx = len(entries)
            ids.append(idx)
            entry = {"name": name, "child": _NONE, "left": _NONE, "right": _NONE, "start": 0, "size": 0}
            entries.append(entry)
            if isinstance(value, dict):
                entry["type"] = 1
                add(idx, value)
                continue
            entry.update(type=2, size=len(value), start=_END)
            if len(value) >= 4096:
                entry["start"] = chain(value)
            elif value:
                first = len(minifat)
                count = (len(value) + 63) // 64
                minifat.extend([first + i + 1 for i in range(count - 1)] + [_END])
                entry["start"] = first
                mini.extend(value.ljust(count * 64, b"\0"))

        def balance(part: List[int]) -> int:
            if not part:
                return _NONE
            mid = len(part) // 2
            entries[part[mid]]["left"] = balance(part[:mid])
            entries[part[mid]]["right"] = balance(part[mid + 1:])
            return part[mid]

        entries[parent]["child"] = balance(ids)

    add(0, tree)
    entries[0].update(start=chain(bytes(mini)) if mini else _END, size=len(mini))
    minifat_start = chain(b"".join(struct.pack("<I", v) for v in minifat).ljust(512, b"\xff")) if minifat else _END
    minifat_count = (len(minifat) * 4 + 511) // 512
    directory = bytearray()
    for e in entries:
        name = (e["name"] + "\0").encode("utf-16-le")
        directory += name.ljust(64, b"\0") + struct.pack(
            "<HBBIII16xI8x8xIQ", len(name), e["type"], 1, e["left"], e["right"], e["child"], 0, e["start"], e["size"])
    while len(directory) % 512:
        directory += b"\0" * 64 + struct.pack("<HBBIII16xI8x8xIQ", 0, 0, 0, _NONE, _NONE, _NONE, 0, 0, 0)
    dir_start = chain(bytes(directory))
    fat_count = 1
    while (len(fat) + fat_count) > fat_count * 128:
        fat_count += 1
    fat_start = len(fat)
    fat += [_FATSECT] * fat_count
    fat += [_FREE] * (fat_count * 128 - len(fat))
    raw_fat = b"".join(struct.pack("<I", v) for v in fat)
    header = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 16 + struct.pack(
        "<HHHHH6xIIIIIIIII", 0x3E, 3, 0xFFFE, 9, 6, 0, fat_count, dir_start, 0, 4096,
        minifat_start, minifat_count, _END, 0)
    difat = [fat_start + i for i in range(fat_count)] + [_FREE] * (109 - fat_count)
    return header + b"".join(struct.pack("<I", v) for v in difat) + b"".join(sectors) + raw_fat


def build_msg(subject="", body="", html=b"", sender="", address="", to="", attachments=(),
              unicode_text=True, codepage=1252, rtf=b"") -> bytes:
    """Outlook-Nachricht. *attachments*: (Name, MIME-Typ, Inhalt oder None fuer eingebettete Mail)."""
    suffix, codec = ("001F", "utf-16-le") if unicode_text else ("001E", f"cp{codepage}")

    def props(header: int, *pairs) -> bytes:
        return b"\0" * header + b"".join(struct.pack("<HHIQ", kind, prop, 6, val) for kind, prop, val in pairs)

    def texts(values: Dict[int, str]) -> Tree:
        return {f"__substg1.0_{p:04X}{suffix}": v.encode(codec) for p, v in values.items() if v}

    tree: Tree = {"__properties_version1.0": props(32, (3, 0x3FFD, codepage), (0x40, 0x0039, 133571448000000000)),
                  "__nameid_version1.0": {"__substg1.0_00020102": b"x" * 16}}
    tree.update(texts({0x0037: subject, 0x1000: body, 0x0C1A: sender, 0x5D01: address, 0x0E04: to}))
    if html:
        tree["__substg1.0_10130102"] = html
    if rtf:
        tree["__substg1.0_10090102"] = rtf
    for i, (name, ctype, content) in enumerate(attachments):
        storage: Tree = {"__properties_version1.0": props(8, (3, 0x3705, 1))}
        storage.update(texts({0x3707: name, 0x370E: ctype}))
        if content is None:
            storage["__substg1.0_3701000D"] = {"__properties_version1.0": props(24)}
        else:
            storage["__substg1.0_37010102"] = content
        tree[f"__attach_version1.0_#{i:08X}"] = storage
    return build_ole(tree)


def build_pdf(lines: List[str]) -> bytes:
    """Einseitige PDF mit Text (leer: Seite ohne Text wie bei einem Scan)."""
    def esc(line: str) -> bytes:
        return line.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)").encode("cp1252")

    stream = b"BT /F1 11 Tf 14 TL 50 800 Td " + b" ".join(b"(" + esc(v) + b") Tj T*" for v in lines) + b" ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref
    return bytes(out)


def build_order(sender="123456789", receiver="101575519", file_name="SL345678S02", info="",
                email="", packages="  ") -> str:
    """Auftragssatz nach Anlage 2 der Gemeinsamen Grundsaetze Technik."""
    text = (
        "500000" "01" "00000348" "000" "ESOL0" "001" + " " * 5
        + sender.ljust(15) * 2 + receiver.ljust(15) * 2
        + "000000" "000000" + file_name.ljust(11)
        + "20240410143000" + "0" * 14 + "0" * 14 + "0" * 14
        + "000000" "0" "000000001234" "000000002345" "I1" "00" "03" "03"
        + "   " "00000" "00000000" " " "00" "0" + "0" * 10 + "000000"
        + info.ljust(28) + email.ljust(70) + "  " + packages
    )
    assert len(text) == 348, len(text)
    return text
