"""Eingaben: Outlook-Nachrichten, PDF, kodierte Betreffzeilen."""
import base64
from pathlib import Path

import pytest

from binary_samples import build_msg, build_ole, build_order, build_pdf
from py_seudo.engine import PseudoEngine
from py_seudo.loaders import UnreadableInput, msg_to_mime, pdf_text, read_input, readable_text
from py_seudo.samples import SAMPLE_EMAIL, SAMPLE_ESOL

BODY = "Sehr geehrte Frau Krüger,\r\n\r\nPatientin Jana Öztürk, KVNR B234567891, fehlt.\r\n"


@pytest.mark.parametrize("unicode_text", [True, False])
def test_msg_is_anonymized(tmp_path: Path, unicode_text):
    path = tmp_path / "Rückfrage Öztürk.msg"
    path.write_bytes(build_msg(
        subject="Rückfrage Patientin Jana Öztürk", body=BODY, sender="Bernd Krause",
        address="b.krause@kasse.de", to="Praxis Blum", unicode_text=unicode_text))
    loaded = read_input(path)
    assert loaded.kind == "email"
    assert "Jana Öztürk" in loaded.text and "\r" not in loaded.text

    out = PseudoEngine().process(email_text=loaded.text).anonymized_email
    for secret in ("Öztürk", "Jana", "Krüger", "Krause", "Blum", "B234567891", "kasse.de"):
        assert secret not in out
    assert "fehlt" in out


def test_msg_html_only_and_large_body():
    html = "<html><body><p>Patient Karl Lehnert</p>" + "<p>Zeile</p>" * 800 + "</body></html>"
    text = msg_to_mime(build_msg(subject="x", html=html.encode("cp1252")))
    assert "text/html" in text
    assert "Lehnert" not in PseudoEngine().process(email_text=text).anonymized_email


def test_msg_header_injection_is_neutralized():
    text = msg_to_mime(build_msg(subject="Hallo\r\nX-Evil: 1\r\n\r\nPatient", body="Text"))
    assert "Subject: Hallo X-Evil: 1 Patient\n" in text


def test_msg_attachments():
    text = msg_to_mime(build_msg(subject="Protokoll", body="siehe Anhang", attachments=[
        ("Fehler Lehnert.txt", "", "Patient: Karl Lehnert\n".encode("cp1252")),
        ("Protokoll Lehnert.pdf", "", build_pdf(["Patient: Karl Lehnert", "Fehler 40020 Belegnummer"])),
        ("Foto Lehnert.png", "image/png", b"\x89PNG\0\1\2"),
        ("Weiterleitung", "", None),
    ]))
    result = PseudoEngine().process(email_text=text)
    out = result.anonymized_email
    assert "Lehnert" not in out
    assert "Fehler 40020" in out
    assert "Anhang entfernt (image/png, 7 Byte)" in out
    assert "Anhang entfernt (application/vnd.ms-outlook" in out
    # PDF-Text wird nie ungeprueft freigegeben
    assert any("Text aus PDF-Anhang" in s.text for s in result.suspicions)


def test_msg_rtf_only_and_foreign_ole_are_rejected():
    with pytest.raises(UnreadableInput, match="RTF"):
        msg_to_mime(build_msg(subject="x", rtf=b"abc"))
    with pytest.raises(UnreadableInput, match="keine Outlook-Nachricht"):
        msg_to_mime(build_ole({"WordDocument": b"Anna Meier"}))
    with pytest.raises(UnreadableInput):
        msg_to_mime(b"\xd0\xcf\x11\xe0" + b"kaputt" * 50)


def test_pdf_file_is_read_and_always_reported(tmp_path: Path):
    path = tmp_path / "protokoll.pdf"
    path.write_bytes(build_pdf(["Fehlerprotokoll", "Patient: Jana Öztürk", "KVNR B234567891"]))
    result = PseudoEngine().process(email_text=read_input(path).text)
    assert "Öztürk" not in result.anonymized_email and "B234567891" not in result.anonymized_email
    marker = [s.text for s in result.suspicions if "Text aus PDF-Datei" in s.text]
    assert len(marker) == 1
    result.acknowledged.update(marker)
    from py_seudo.verify import recheck
    assert recheck(result) == []


def test_pdf_without_text_is_rejected():
    with pytest.raises(UnreadableInput, match="Scan"):
        pdf_text(build_pdf([]))
    with pytest.raises(UnreadableInput):
        pdf_text(b"%PDF-1.4 kaputt")


def test_other_binary_is_rejected(tmp_path: Path):
    path = tmp_path / "x.bin"
    path.write_bytes(b"Anna\0Meier")
    with pytest.raises(UnreadableInput):
        read_input(path)


def test_kind_detection(tmp_path: Path):
    for text, kind in ((SAMPLE_ESOL, "esol"), (SAMPLE_EMAIL, "email"), (build_order(), "order")):
        path = tmp_path / kind
        path.write_text(text, encoding="utf-8")
        assert read_input(path).kind == kind


@pytest.mark.parametrize("charset, coding", [("utf-8", "B"), ("iso-8859-1", "Q")])
def test_encoded_subject_is_anonymized(charset, coding):
    subject = "Rückfrage Patientin Jana Öztürk"
    if coding == "B":
        encoded = base64.b64encode(subject.encode(charset)).decode()
    else:
        encoded = "".join(f"={b:02X}" for b in subject.encode(charset))
    mail = f"From: a@b.de\nTo: c@d.de\nSubject: =?{charset}?{coding}?{encoded}?=\n\nText\n"
    out = PseudoEngine().process(email_text=mail).anonymized_email
    assert "=?" not in out.split("\n\n")[0]
    assert "Öztürk" not in out and "Rückfrage" in out


def test_broken_encoded_subject_is_removed():
    mail = "From: a@b.de\nTo: c@d.de\nSubject: =?utf-7x?B?SsO8cmdlbiBNw7xsbGVy?=\n\nText\n"
    out = PseudoEngine().process(email_text=mail).anonymized_email
    assert "SsO8" not in out and "Betreff nicht lesbar" in out


def test_readable_text_decodes_mail():
    payload = base64.b64encode("Gruß Mustermann_1".encode()).decode()
    mail = ("From: a@b.de\nTo: c@d.de\nSubject: Re: X\nContent-Type: text/plain; charset=utf-8\n"
            f"Content-Transfer-Encoding: base64\n\n{payload}\n")
    assert "Gruß Mustermann_1" in readable_text(mail)
