"""EDIFACT ESOL Anonymizer for German Healthcare Billing (§ 302 SGB V)."""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import date
from typing import Dict, List, Optional, Sequence, Set, Tuple

from py_seudo.edifact.tokenizer import EdifactParser, EdifactSegment, serialize_segments
from py_seudo.models import CaseState, MappingEntry, ReplacementCategory, Suspicion
from py_seudo.validators import (
    generate_mirrored_ik,
    generate_mirrored_kvnr,
    mirror_invoice_defect,
    validate_ik,
    validate_kvnr,
)


class EsolAnonymizer:
    """Anonymizes ESOL / EDIFACT billing files while maintaining syntactic validity

    and technical error-diagnostic data (Kassen-IK, diagnoses, position numbers).
    """

    def __init__(
        self,
        raw_edifact: str,
        specified_practice_ik: Optional[str] = None,
        known_defects: Optional[Dict[str, Dict[str, str]]] = None,
        prior: Optional[CaseState] = None,
    ):
        self.raw_edifact = raw_edifact
        self.specified_practice_ik = specified_practice_ik
        self.known_defects = dict(known_defects or {})
        self.parser = EdifactParser(raw_edifact)
        self.segments = self.parser.parse_segments()

        # State tracking
        self.practice_iks: Set[str] = set()
        self.kassen_iks: Set[str] = set()
        self.detected_entities: Dict[str, MappingEntry] = {}
        self.suspicions: List[Suspicion] = []

        # Counters for generating consistent pseudonyms
        self._patient_counter = 0
        self._doctor_counter = 0
        self._practice_counter = 0
        self._invoice_counter = 0
        self._recipe_counter = 0
        self._lanr_counter = 0
        self._bsnr_counter = 0
        self._other_counter = 0
        self._receipt_counter = 0
        self._after_inv = False  # naechstes NAD gehoert zum INV davor (SLLA)

        # Eine Nummer pro Patient: KVNR, Name, Adresse leiten sich daraus ab,
        # damit derselbe Patient ueberall dieselben Pseudonyme bekommt.
        self._patient_ids: Dict[str, int] = {}
        self._patient_seq = 0
        self._kvnr_taken: Set[str] = set()
        if prior is not None:
            self._load_prior(prior)
        self._pending_kvnr: Optional[str] = None  # INV-KVNR fuer das folgende NAD (SLLA)

        # Bezugsdatum der Datei (UNB) -- trennt Geburts- von Leistungsdaten.
        self._reference_date: Optional[date] = None

        # Pre-pass to discover practice and kassen IKs
        self._discover_institutions()

    _COUNTERS = ("patient_seq", "patient", "doctor", "practice", "invoice", "recipe",
                 "lanr", "bsnr", "other", "receipt")

    def _counter_attr(self, name: str) -> str:
        return "_patient_seq" if name == "patient_seq" else f"_{name}_counter"

    def _load_prior(self, prior: CaseState) -> None:
        """Pseudonyme und Zaehler aus der Fallakte uebernehmen."""
        for m in prior.mappings:
            self.detected_entities[m.original] = replace(m, count=0)
        self.practice_iks |= set(prior.practice_iks)
        self.kassen_iks |= set(prior.kassen_iks)
        self._patient_ids = dict(prior.patient_ids)
        for name in self._COUNTERS:
            setattr(self, self._counter_attr(name), int(prior.counters.get(name, 0)))
        # Die E-Mail vergibt eigene Nummern oberhalb der Zaehler. Neue Patienten
        # und Aerzte muessen darueber beginnen, sonst teilen sich zwei Personen eine.
        highest = 0
        for m in prior.mappings:
            for hit in re.finditer(r"_(\d+)\b", m.pseudonym):
                highest = max(highest, int(hit.group(1)))
            if m.category == ReplacementCategory.KVNR:
                self._kvnr_taken.add(m.pseudonym)
            if m.category == ReplacementCategory.KVNR and re.fullmatch(r"X\d{9}", m.pseudonym):
                highest = max(highest, int(m.pseudonym[1:9]) + 1)
        self._patient_seq = max(self._patient_seq, highest)
        self._doctor_counter = max(self._doctor_counter, highest)

    def counters(self) -> Dict[str, int]:
        return {name: getattr(self, self._counter_attr(name)) for name in self._COUNTERS}

    @property
    def patient_ids(self) -> Dict[str, int]:
        return dict(self._patient_ids)

    def _apply_manual_entries(self) -> None:
        """Von Hand angelegte Ersetzungen aus der Fallakte auch hier anwenden."""
        manual = [e for e in self.detected_entities.values()
                  if e.is_manual and not e.count and len(e.original) >= 2 and e.original != e.pseudonym]
        for entry in sorted(manual, key=lambda e: -len(e.original)):
            rx = re.compile(rf"(?<!\w){re.escape(entry.original)}(?!\w)")
            for seg in self.segments:
                if seg.tag in ("UNA", "UNH", "UNT", "UNZ"):
                    continue
                for elem in seg.elements:
                    for c, value in enumerate(elem):
                        if entry.original in value:
                            elem[c], n = rx.subn(lambda _m: entry.pseudonym, value)
                            entry.count += n

    def _discover_institutions(self) -> None:
        """Scan segments to reliably distinguish Practice-IK from Krankenkassen-IK."""
        if self.specified_practice_ik:
            self.practice_iks.add(self.specified_practice_ik.strip())

        for idx, seg in enumerate(self.segments):
            tag = seg.tag

            # UNB segment: UNB+UNOC:3+SenderIK:Qual+ReceiverIK:Qual+...
            if tag == "UNB":
                sender_ik = seg.get_element(1, 0).strip()
                receiver_ik = seg.get_element(2, 0).strip()
                self._reference_date = self._parse_date(seg.get_element(3, 0).strip())
                if sender_ik and re.match(r"^[A-Za-z0-9]{6,14}$", sender_ik):
                    if not self.specified_practice_ik:
                        self.practice_iks.add(sender_ik)
                if receiver_ik and re.match(r"^[A-Za-z0-9]{6,14}$", receiver_ik):
                    self.kassen_iks.add(receiver_ik)
                    is_val, err_code, exp_cd = validate_ik(receiver_ik)
                    if not is_val:
                        self.suspicions.append(
                            Suspicion(
                                text=receiver_ik,
                                line=idx + 1,
                                reason=f"Kostenträger-IK (Empfänger UNB) hat Prüfziffern-/Formatfehler: {err_code}",
                            )
                        )

            # NAD segment
            elif tag == "NAD":
                qual = seg.get_element(0, 0).strip()
                ik_or_id = seg.get_element(1, 0).strip()

                if qual in ("FPR", "LE", "LBO"):
                    if ik_or_id and re.match(r"^[A-Za-z0-9]{6,14}$", ik_or_id):
                        self.practice_iks.add(ik_or_id)

                elif qual in ("KTR", "KK"):
                    if ik_or_id and re.match(r"^[A-Za-z0-9]{6,14}$", ik_or_id):
                        self.kassen_iks.add(ik_or_id)
                        is_val, err_code, exp_cd = validate_ik(ik_or_id)
                        if not is_val:
                            self.suspicions.append(
                                Suspicion(
                                    text=ik_or_id,
                                    line=idx + 1,
                                    reason=f"Kostenträger-IK (NAD+KTR) hat Prüfziffern-/Formatfehler: {err_code}",
                                )
                            )

            # FKT segment
            elif tag == "FKT":
                # Layout 1: FKT+01+IK_LE+IK_KTR...
                # Layout 2: FKT+01++IK_LE+IK_KTR+IK_KTR+IK_LE (SLLA/SLGA:21)
                ik_pos1 = seg.get_element(1, 0).strip()
                ik_pos2 = seg.get_element(2, 0).strip()
                ik_pos3 = seg.get_element(3, 0).strip()

                if ik_pos1 and re.match(r"^[A-Za-z0-9]{6,14}$", ik_pos1):
                    self.practice_iks.add(ik_pos1)
                    if ik_pos2 and re.match(r"^[A-Za-z0-9]{6,14}$", ik_pos2):
                        self.kassen_iks.add(ik_pos2)
                elif not ik_pos1 and ik_pos2 and re.match(r"^[A-Za-z0-9]{6,14}$", ik_pos2):
                    self.practice_iks.add(ik_pos2)
                    # Abrechnungsstelle mit Inkassovollmacht (letztes Feld)
                    ik_billing = seg.get_element(5, 0).strip()
                    if re.match(r"^[A-Za-z0-9]{6,14}$", ik_billing):
                        self.practice_iks.add(ik_billing)
                    # Layout 2: FKT+01++IK_LE+IK_KTR+IK_KTR+IK_LE -- beide
                    # Kostentraeger-Positionen auswerten.
                    for ik_ktr in (ik_pos3, seg.get_element(4, 0).strip()):
                        if ik_ktr and re.match(r"^[A-Za-z0-9]{6,14}$", ik_ktr):
                            self.kassen_iks.add(ik_ktr)

        for p_ik in self.practice_iks:
            if p_ik in self.kassen_iks:
                self.kassen_iks.remove(p_ik)

    def _get_or_create_mapping(
        self,
        original: str,
        category: ReplacementCategory,
        description: str = "",
        force_error: Optional[str] = None,
        diagnostic_override: str = "",
        prefix_default: str = "RE",
        counter: Optional[int] = None,
    ) -> str:
        """Retrieve existing pseudonym or generate a new (possibly defect-mirrored) one."""
        if not original:
            return ""

        orig_clean = original.strip()
        if orig_clean in self.detected_entities:
            entry = self.detected_entities[orig_clean]
            entry.count += 1
            return entry.pseudonym

        pseudonym, is_mirrored, note = self._generate_pseudonym(
            orig_clean,
            category,
            force_error=force_error,
            diagnostic_override=diagnostic_override,
            prefix_default=prefix_default,
            counter=counter,
        )
        desc = description
        if is_mirrored and note:
            desc = f"{description} [{note}]" if description else note

        self.detected_entities[orig_clean] = MappingEntry(
            original=orig_clean,
            pseudonym=pseudonym,
            category=category,
            count=1,
            description=desc,
            error_mirrored=is_mirrored,
            diagnostic_note=note,
        )
        return pseudonym

    def _generate_pseudonym(
        self,
        orig: str,
        category: ReplacementCategory,
        force_error: Optional[str] = None,
        diagnostic_override: str = "",
        prefix_default: str = "RE",
        counter: Optional[int] = None,
    ) -> Tuple[str, bool, str]:
        """Generate syntactically compliant or defect-mirrored dummy values."""
        defect_info = self.known_defects.get(orig, {})
        f_err = force_error or defect_info.get("error_type")
        diag_ovr = diagnostic_override or defect_info.get("diagnostic_note", "")

        if category == ReplacementCategory.PRACTICE_IK:
            self._practice_counter += 1
            return generate_mirrored_ik(
                orig,
                self._practice_counter,
                force_error=f_err,
                diagnostic_override=diag_ovr,
            )

        elif category == ReplacementCategory.KVNR:
            if counter is None:
                counter = self._new_patient_index()
            for _ in range(3):
                made = generate_mirrored_kvnr(
                    orig, counter, force_error=f_err, diagnostic_override=diag_ovr
                )
                if made[0] not in self._kvnr_taken:
                    break
                # Schon an eine andere Nummer vergeben (korrigierte KVNR, Person
                # aus der E-Mail) -- zwei Nummern duerfen nicht verschmelzen.
                counter = self._new_patient_index()
            self._kvnr_taken.add(made[0])
            return made

        elif category == ReplacementCategory.INVOICE_NUMBER:
            if prefix_default == "BELEG" or orig.startswith("BELEG"):
                self._recipe_counter += 1
                ctr = self._recipe_counter
            else:
                self._invoice_counter += 1
                ctr = self._invoice_counter

            return mirror_invoice_defect(
                orig,
                ctr,
                prefix_default=prefix_default,
                force_error=f_err,
                diagnostic_override=diag_ovr,
            )

        elif category == ReplacementCategory.PATIENT_NAME:
            self._patient_counter = max(self._patient_counter, 1)
            num = self._patient_counter
            if " " in orig or "," in orig:
                return f"Mustermann_{num}, Max_{num}", False, ""
            return f"Patient_{num}", False, ""

        elif category == ReplacementCategory.BIRTHDATE:
            if re.match(r"^\d{8}$", orig):
                year = orig[:4]
                return f"{year}0615", False, ""
            elif re.match(r"^\d{2}\.\d{2}\.\d{4}$", orig):
                year = orig[-4:]
                return f"15.06.{year}", False, ""
            return orig, False, ""

        elif category == ReplacementCategory.DOCTOR_NAME:
            self._doctor_counter += 1
            return f"Dr. med. Musterarzt_{self._doctor_counter}", False, ""

        elif category == ReplacementCategory.DOCTOR_LANR:
            self._lanr_counter += 1
            return self._shaped_id(orig, "888", self._lanr_counter, "LANR")

        elif category == ReplacementCategory.DOCTOR_BSNR:
            self._bsnr_counter += 1
            return self._shaped_id(orig, "777", self._bsnr_counter, "BSNR")

        elif category == ReplacementCategory.ADDRESS:
            return "Musterstrasse 42", False, ""

        return f"ANON_{orig}", False, ""

    # ------------------------------------------------------------------
    # Hilfen
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_date(value: str) -> Optional[date]:
        """CCYYMMDD oder YYMMDD (UNB) -> date; sonst None."""
        try:
            if re.fullmatch(r"\d{8}", value):
                return date(int(value[:4]), int(value[4:6]), int(value[6:]))
            if re.fullmatch(r"\d{6}", value):
                return date(2000 + int(value[:2]), int(value[2:4]), int(value[4:]))
        except ValueError:
            return None
        return None

    def _looks_like_birthdate(self, value: str) -> bool:
        """Liegt das Datum deutlich vor dem Dateidatum?

        Leistungs- und Verordnungsdaten liegen hoechstens wenige Monate vor der
        Abrechnung, Geburtsdaten (fast immer) Jahre. Zwei Jahre Abstand trennen
        beides zuverlaessig, ohne Leistungsdaten zu zerstoeren.
        """
        d = self._parse_date(value)
        if d is None:
            return False
        ref = self._reference_date or date.today()
        try:
            cutoff = ref.replace(year=ref.year - 2)
        except ValueError:  # 29.02.
            cutoff = ref.replace(year=ref.year - 2, day=28)
        return d < cutoff

    @staticmethod
    def _shaped_id(orig: str, prefix: str, counter: int, label: str) -> Tuple[str, bool, str]:
        """Pseudonym fuer LANR/BSNR, das Laenge und Zeichenart des Originals spiegelt.

        Abweichende Laengen oder Zeichen sind genau die Fehler, die man an
        Entwickler weitergeben will -- sie sollen im Pseudonym sichtbar bleiben.
        """
        expected = 9
        source = f"{prefix}{counter:06d}"
        if orig.isdigit() and len(orig) == expected:
            return source, False, ""
        if orig.isdigit():
            body = f"{prefix}{counter:0{max(len(orig) - len(prefix), 1)}d}"
            pseudo = body[-len(orig):] if len(body) > len(orig) else body
            return pseudo, True, f"{label} mit {len(orig)} statt {expected} Stellen – Formatfehler gespiegelt"
        digits = iter(source * (len(orig) // len(source) + 1))
        pseudo = "".join(
            "X" if ch.isalpha() else next(digits) if ch.isdigit() else ch for ch in orig
        )
        return pseudo, True, f"{label} mit unzulässigen Zeichen – Format gespiegelt"

    def _new_patient_index(self) -> int:
        self._patient_seq += 1
        return self._patient_seq

    def _patient_index(self, *keys: Optional[str]) -> int:
        """Stabile Nummer pro Patient (ueber KVNR oder Name)."""
        idx = next((self._patient_ids[k] for k in keys if k and k in self._patient_ids), None)
        if idx is None:
            idx = self._index_from_name(keys)
        if idx is None:
            idx = self._new_patient_index()
        for k in keys:
            if k:
                self._patient_ids.setdefault(k, idx)
        return idx

    def _index_from_name(self, keys: Sequence[Optional[str]]) -> Optional[int]:
        """Nummer einer Person, die bisher nur aus einer E-Mail des Falls bekannt ist."""
        for key in keys:
            if not key or not key.startswith("name:"):
                continue
            nachname, vorname, *_ = key[5:].split("|") + [""]
            entry = self.detected_entities.get(f"{vorname} {nachname}")
            m = re.search(r"Mustermann_(\d+)\b", entry.pseudonym) if entry and vorname else None
            if m:
                return int(m.group(1))
        return None

    def _set_mapping(
        self, original: str, pseudonym: str, category: ReplacementCategory, description: str
    ) -> str:
        """Festes Pseudonym registrieren -- oder das bereits vergebene wiederverwenden.

        Frueher wurde an vielen Stellen ``detected_entities[...] = ...`` direkt
        geschrieben. Derselbe Patient bekam dadurch bei jedem Vorkommen ein neues
        Pseudonym, und die Mapping-Tabelle kannte nur das letzte.
        """
        orig = (original or "").strip()
        if not orig:
            return original
        entry = self.detected_entities.get(orig)
        if entry is not None:
            entry.count += 1
            return entry.pseudonym
        # pseudonym == orig kommt nur noch vor, wenn der Wert bereits ein
        # Platzhalter von py-seudo ist (zweiter Lauf). Dynamische Werte wie PLZ
        # nutzen 00xxx und koennen keiner echten Angabe mehr gleichen.
        self.detected_entities[orig] = MappingEntry(
            original=orig, pseudonym=pseudonym, category=category, count=1, description=description
        )
        return pseudonym

    def _register_alias(
        self, original: str, pseudonym: str, category: ReplacementCategory, description: str
    ) -> None:
        """Schreibweise fuer die E-Mail-Seite merken (z. B. 'Vorname Nachname')."""
        orig = original.strip()
        if orig and orig not in self.detected_entities:
            self.detected_entities[orig] = MappingEntry(
                original=orig, pseudonym=pseudonym, category=category, count=0, description=description
            )

    def _id(self, value: str, category: ReplacementCategory, description: str, **kw) -> str:
        return self._get_or_create_mapping(value.strip(), category, description, **kw) if value.strip() else value

    def _patient_fields(
        self, seg: EdifactSegment, indices: List[int], idx: int, source: str
    ) -> None:
        """Name, Strasse, Ort, PLZ eines Patienten aus der Patientennummer ableiten."""
        if not indices:
            return
        surname_ps, forename_ps = f"Mustermann_{idx}", f"Max_{idx}"
        nachname = seg.get_element(indices[0], 0)
        surname_ps = self._set_mapping(nachname, surname_ps, ReplacementCategory.PATIENT_NAME, f"Patient Nachname ({source})")
        seg.set_element(indices[0], surname_ps, 0)

        if len(indices) > 1:
            vorname = seg.get_element(indices[1], 0)
            forename_ps = self._set_mapping(vorname, forename_ps, ReplacementCategory.PATIENT_NAME, f"Patient Vorname ({source})")
            seg.set_element(indices[1], forename_ps, 0)
            self._register_alias(f"{vorname.strip()} {nachname.strip()}", f"{forename_ps} {surname_ps}",
                                 ReplacementCategory.PATIENT_NAME, "Patient Vollname")
            self._register_alias(f"{nachname.strip()}, {vorname.strip()}", f"{surname_ps}, {forename_ps}",
                                 ReplacementCategory.PATIENT_NAME, "Patient Vollname (Nachname, Vorname)")

        if len(indices) > 2:
            street = seg.get_element(indices[2], 0)
            seg.set_element(indices[2], self._set_mapping(street, f"Musterweg {10 + idx}", ReplacementCategory.ADDRESS, "Patient Strasse"), 0)
        if len(indices) > 3:
            city = seg.get_element(indices[3], 0)
            seg.set_element(indices[3], self._set_mapping(city, "Musterort", ReplacementCategory.ADDRESS, "Patient Ort"), 0)
        for i in indices[4:]:
            val = seg.get_element(i, 0)
            if re.fullmatch(r"\d{5}", val.strip()):
                # 00xxx ist in Deutschland nicht vergeben -> kann nie einer echten PLZ gleichen.
                seg.set_element(i, self._set_mapping(val, f"{idx:05d}", ReplacementCategory.ADDRESS, "Patient PLZ"), 0)

    def _register_birthdate(self, value: str, description: str) -> str:
        pseudo = self._get_or_create_mapping(value, ReplacementCategory.BIRTHDATE, description)
        de_date = f"{value[6:8]}.{value[4:6]}.{value[:4]}"
        self._register_alias(de_date, f"15.06.{value[:4]}", ReplacementCategory.BIRTHDATE, "Geburtsdatum (DD.MM.YYYY)")
        return pseudo

    def _generic_pseudonym(self, value: str) -> str:
        """Ersatzwert fuer ein Feld, dessen Bedeutung unbekannt ist."""
        v = value.strip()
        if v in self.detected_entities:
            entry = self.detected_entities[v]
            entry.count += 1
            return entry.pseudonym
        if re.fullmatch(r"[A-Z]\d{9}", v):
            return self._get_or_create_mapping(v, ReplacementCategory.KVNR, "Versichertennummer (unbekanntes Layout)")
        if re.fullmatch(r"\d{8}", v) and self._parse_date(v):
            return self._register_birthdate(v, "Datum (unbekanntes Layout)")
        if re.fullmatch(r"\d{5}", v):
            return self._set_mapping(v, "00999", ReplacementCategory.ADDRESS, "PLZ (unbekanntes Layout)")
        if "@" in v:
            return self._set_mapping(v, "kontakt@beispiel.invalid", ReplacementCategory.CONTACT_INFO, "E-Mail (unbekanntes Layout)")
        if v.isdigit():
            self._other_counter += 1
            return self._set_mapping(v, self._shaped_id(v, "555", self._other_counter, "Nummer")[0],
                                     ReplacementCategory.OTHER, "Kennnummer (unbekanntes Layout)")
        self._other_counter += 1
        return self._set_mapping(v, f"Angabe_{self._other_counter}", ReplacementCategory.OTHER, "Feld (unbekanntes Layout)")

    def _anonymize_unknown_nad(self, seg: EdifactSegment, line: int) -> None:
        """NAD, dessen Layout nicht erkannt wurde: alles ersetzen und melden.

        Frueher lief ein solches Segment unveraendert durch. Jetzt wird jedes
        Feld ausser Qualifier, Kassen-IK und Laenderkennzeichen ersetzt -- im
        Zweifel geht damit ein Diagnosewert verloren, aber kein Personenbezug raus.
        """
        first = seg.get_element(0, 0).strip()
        start = 1 if re.fullmatch(r"[A-Z0-9]{1,3}", first) else 0
        for i in range(start, len(seg.elements)):
            for c in range(len(seg.elements[i])):
                val = seg.get_element(i, c)
                if not val.strip() or val.strip() in self.kassen_iks:
                    continue
                if i == len(seg.elements) - 1 and re.fullmatch(r"[A-Z]{2}", val.strip()):
                    continue  # Laenderkennzeichen
                seg.set_element(i, self._generic_pseudonym(val), c)
        marker = f"NAD+{seg.get_element(0, 0)}"
        self.suspicions.append(
            Suspicion(
                text=marker,
                line=line,
                reason="Unbekanntes NAD-Layout – alle Felder vorsorglich ersetzt, bitte prüfen",
            )
        )

    _PHONE_QUALIFIERS = {"TE", "FX", "MO", "AL", "AH", "AJ", "TL"}

    def _anonymize_com(self, seg: EdifactSegment) -> None:
        """COM: Telefon, Fax, E-Mail der Praxis -- immer ersetzen."""
        for i in range(len(seg.elements)):
            value = seg.get_element(i, 0)
            if not value.strip():
                continue
            qual = seg.get_element(i, 1).strip().upper()
            if qual == "EM" or "@" in value:
                pseudo = self._set_mapping(value, "kontakt@beispiel.invalid", ReplacementCategory.CONTACT_INFO, "E-Mail (COM)")
            elif qual in self._PHONE_QUALIFIERS or re.search(r"\d", value):
                pseudo = self._set_mapping(value, "+49 000 0000000", ReplacementCategory.CONTACT_INFO, "Telefon/Fax (COM)")
            else:
                pseudo = self._generic_pseudonym(value)
            seg.set_element(i, pseudo, 0)

    def _anonymize_nam(self, seg: EdifactSegment) -> None:
        """NAM (Praxisangaben in SLGA): Name, Anschrift, Kontakt -- alle Felder."""
        for i in range(len(seg.elements)):
            value = seg.get_element(i, 0)
            v = value.strip()
            if not v:
                continue
            if i == 0:
                pseudo = self._set_mapping(v, "Praxis fuer Therapie Musterpraxis", ReplacementCategory.PRACTICE_NAME, "Praxisname (NAM)")
            elif "@" in v:
                pseudo = self._set_mapping(v, "kontakt@beispiel.invalid", ReplacementCategory.CONTACT_INFO, "Praxis E-Mail / Kontakt (NAM)")
            elif re.fullmatch(r"\d{5}\s+\S.*", v):
                pseudo = self._set_mapping(v, "00999 Musterstadt", ReplacementCategory.ADDRESS, "Praxis PLZ und Ort (NAM)")
            elif re.search(r"\d", v) and re.search(r"[A-Za-zÄÖÜäöüß]", v):
                pseudo = self._set_mapping(v, "Musterpraxisweg 1", ReplacementCategory.ADDRESS, "Praxis Strasse (NAM)")
            elif re.fullmatch(r"[\d\s/()+-]{6,}", v):
                pseudo = self._set_mapping(v, "+49 000 0000000", ReplacementCategory.CONTACT_INFO, "Praxis Telefon (NAM)")
            else:
                pseudo = self._generic_pseudonym(v)
            seg.set_element(i, pseudo, 0)

    def _anonymize_free_text(
        self, seg: EdifactSegment, line: int, fields: Optional[Sequence[int]] = None,
        reason: str = "",
    ) -> None:
        """Freitext durch die Namens-/Kontakterkennung der E-Mail schicken.

        Freitext ist die Stelle, an der in Fehlerdateien Klarnamen auftauchen.
        Bekannte Werte aus der Datei, Namen mit Kontext ("Patientin ..."),
        Telefonnummern, E-Mail-Adressen und KVNR werden ersetzt. Weil Namen
        ohne Kontext nicht sicher erkennbar sind, wird das Segment zusaetzlich
        zur Pruefung gemeldet.

        *fields*: Freitextfelder laut Spezifikation; ohne Angabe alle Felder
        (kurze Codes werden dann uebersprungen).
        """
        from py_seudo.email.anonymizer import EmailAnonymizer  # lokal: vermeidet Zyklus

        has_text = False
        for i in range(len(seg.elements)) if fields is None else fields:
            for c in range(len(seg.elements[i]) if i < len(seg.elements) else 0):
                text = seg.get_element(i, c)
                if fields is None and re.fullmatch(r"[A-Z0-9]{1,3}", text.strip()):
                    continue  # Qualifier / Code
                if not re.search(r"[A-Za-zÄÖÜäöüß]{2,}|\d{6,}", text):
                    continue
                anon = EmailAnonymizer(
                    raw_email=text,
                    shared_mappings=self.detected_entities,
                    practice_iks=list(self.practice_iks),
                    kassen_iks=list(self.kassen_iks),
                )
                cleaned = anon._apply_replacements(text, section=f"{seg.tag} Zeile {line}")
                for m in anon.email_mappings:
                    if m.original not in self.detected_entities:
                        self.detected_entities[m.original] = m
                for sus in anon.suspicions:
                    self.suspicions.append(Suspicion(text=sus.text, line=line, reason=sus.reason))
                seg.set_element(i, cleaned, c)
                has_text = has_text or bool(re.search(r"[A-Za-zÄÖÜäöüß]{2,}", cleaned))
        if has_text or fields is None:
            self._report_segment(seg, line, reason or f"Freitext ({seg.tag}) – bitte auf Namen prüfen")

    def _report_segment(self, seg: EdifactSegment, line: int, reason: str) -> None:
        """Ganzes Segment melden.

        Der Meldetext ist das vollstaendige Segment, wie es im Output steht: Eine
        Freigabe gilt fuer genau diesen Text und nicht fuer ein anderes Segment,
        das nur gleich anfaengt.
        """
        text = seg.to_edifact().strip()
        if text.endswith(seg.delimiters.segment_terminator):
            text = text[:-1]
        self.suspicions.append(Suspicion(text=text, line=line, reason=reason))

    # ------------------------------------------------------------------
    # Feldbelegung nach Technischer Anlage 1 (§ 302 SGB V), Version 21/22
    # ------------------------------------------------------------------

    #: BSNR im ersten, LANR im zweiten Feld
    _PRESCRIPTION_SEGMENTS = frozenset({"ZHE", "ZHI", "ZHK", "ZKT", "ZSP", "ZHH", "ZHB", "ZUV"})
    #: Freitextfelder: Begruendung, Diagnosetext (ZHE siehe _free_text_fields)
    _FREE_TEXT_FIELDS = {"TXT": (0,), "DIA": (1,)}
    #: Eindeutige Kennungen einzelner Faelle
    _CASE_ID_FIELDS = {
        "SKZ": (0, "Genehmigungskennzeichen (SKZ)"),
        "EVO": (0, "eVO-ID (EVO)"),
        "UST": (0, "Steuernummer (UST)"),
        "ZZL": (5, "Einsatz-ID (ZZL)"),
    }
    #: Abfahrts- und Zielort, bei Krankentransport oft die Patientenadresse
    _ROUTE_FIELDS_FROM = {"KTL": 1, "EHB": 5}
    _ENVELOPE_SEGMENTS = frozenset({"UNA", "UNB", "UNH", "UNT", "UNZ"})
    #: Alles, wofuer eine Feldbelegung bekannt ist. Der Rest wird gemeldet.
    _KNOWN_SEGMENTS = _ENVELOPE_SEGMENTS | _PRESCRIPTION_SEGMENTS | frozenset(
        "FKT REC UST SKO GES NAM INV URI NAD IMG EVO DTM COM FTX BES TXT DIA SKZ MWS MEH "
        "EHI EHE EHK EHH EKT EHB EHP EHA ENF SUT AHK ASK EMP ERS ESK ESH ESP ELP EGV HEL HEB HIL "
        "ZUZ ZUH ZUK GZF KTL ZZL IBP".split()
    )
    #: Hier haben 9-stellige Nummern eine eigene Behandlung bzw. bleiben stehen.
    _NO_NUMBER_SWEEP = _ENVELOPE_SEGMENTS | frozenset({"FKT", "REC", "INV", "URI", "NAD", "NAM", "COM", "FTX"})
    #: Laut Spezifikation einzutragen, wenn auf der Verordnung keine Nummer steht.
    _MISSING_NUMBER = "999999999"

    @staticmethod
    def _is_amount(value: str) -> bool:
        return bool(re.fullmatch(r"-?\d{1,10}[.,]\d{0,2}|-?\d{1,6}", value.strip()))

    def _is_spec_rec(self, seg: EdifactSegment) -> bool:
        """REC+Sammelrechnung:Einzelrechnung+Datum+Art statt REC+IK+Rechnungsnummer+Datum."""
        if seg.get_element(0, 0).strip() in self.practice_iks:
            return False
        return len(seg.elements[0]) > 1 or bool(re.fullmatch(r"\d{8}", seg.get_element(1, 0).strip())) if seg.elements else False

    def _anonymize_invoice_group(self, seg: EdifactSegment, elem: int, source: str) -> None:
        """Datenelementgruppe Sammel-Rechnungsnummer:Einzel-Rechnungsnummer."""
        number = seg.get_element(elem, 0)
        if number.strip():
            seg.set_element(elem, self._get_or_create_mapping(
                number, ReplacementCategory.INVOICE_NUMBER, f"Rechnungsnummer ({source})"), 0)
        # Einzelnummern sind meist nur laufende Zaehler (0, 1, 2 ...)
        self._anonymize_receipt(seg, elem, f"Einzel-Rechnungsnummer ({source})", comp=1, width=6)

    def _anonymize_receipt(
        self, seg: EdifactSegment, elem: int, description: str, comp: int = 0, width: int = 10
    ) -> None:
        """Belegnummer ersetzen, ohne die zulaessige Feldlaenge zu ueberschreiten.

        Reine Zaehler bis vier Stellen bleiben: Sie sagen ausserhalb der Praxis
        nichts aus, und als globale Ersetzung wuerden sie in der E-Mail
        Jahreszahlen und Mengen treffen.
        """
        value = seg.get_element(elem, comp).strip()
        if not value or re.fullmatch(r"\d{1,4}", value) or len(value) < 3:
            return
        if value not in self.detected_entities:
            self._receipt_counter += 1
        length = max(len(value), 5)
        if len(value) <= width:
            length = min(length, width)
        pseudo = f"B{self._receipt_counter:0{length - 1}d}"
        seg.set_element(elem, self._set_mapping(value, pseudo, ReplacementCategory.INVOICE_NUMBER, description), comp)

    def _case_id(self, value: str, description: str) -> str:
        v = value.strip()
        if v and v not in self.detected_entities:
            self._other_counter += 1
        return self._set_mapping(v, f"KENNUNG{self._other_counter:04d}", ReplacementCategory.OTHER, description)

    def _anonymize_slla_nad(self, seg: EdifactSegment, line: int) -> None:
        """NAD+Nachname+Vorname+Geburtsdatum+Strasse+PLZ+Ort+Land."""
        nachname, vorname, geburt, strasse, plz, ort = (seg.get_element(i, 0).strip() for i in range(6))
        idx = self._patient_index(self._pending_kvnr, f"name:{nachname}|{vorname}|{geburt}")
        self._pending_kvnr = None
        self._patient_fields(seg, [0, 1] if vorname else [0], idx, "NAD")
        if re.fullmatch(r"\d{8}", geburt):
            seg.set_element(2, self._register_birthdate(geburt, "Geburtsdatum (CCYYMMDD)"), 0)
        elif geburt:
            seg.set_element(2, self._generic_pseudonym(geburt), 0)
            self._report_segment(seg, line, "Geburtsdatum hat kein gültiges Format – ersetzt, bitte prüfen")
        for i, value, pseudo, label in (
            (3, strasse, f"Musterweg {10 + idx}", "Patient Strasse"),
            (4, plz, f"{idx:05d}", "Patient PLZ"),
            (5, ort, "Musterort", "Patient Ort"),
        ):
            if value:
                seg.set_element(i, self._set_mapping(value, pseudo, ReplacementCategory.ADDRESS, label), 0)
        for i in range(len(seg.elements)):
            for c in range(1 if i < 6 else 0, len(seg.elements[i])):
                value = seg.get_element(i, c).strip()
                if value and not (i == 6 and re.fullmatch(r"[A-Z]{1,3}", value)):
                    seg.set_element(i, self._generic_pseudonym(value), c)

    def _anonymize_route(self, seg: EdifactSegment, start: int) -> None:
        """Adressen am Inhalt erkennen -- die Positionen in EHB unterscheiden sich je Version."""
        def is_text(i: int) -> bool:
            return bool(re.search(r"[A-Za-zÄÖÜäöüß]{4,}|[A-Za-zÄÖÜäöüß].*\s", seg.get_element(i, 0)))

        def is_country(i: int) -> bool:
            return bool(re.fullmatch(r"[A-Z]{1,3}", seg.get_element(i, 0).strip()))

        for i in range(start, len(seg.elements)):
            value = seg.get_element(i, 0).strip()
            if not value or is_country(i):
                continue
            if is_text(i):
                pseudo, label = f"Musterstelle {i}", "Abfahrts-/Zielort"
            elif re.fullmatch(r"\d{4,7}", value) and (
                seg.tag == "KTL" or is_text(i + 1) or is_country(i + 1) or is_country(i - 1)
                or (not seg.get_element(i + 1, 0).strip() and is_text(i + 2))
            ):
                pseudo, label = "00999", "PLZ Abfahrts-/Zielort"
            else:
                continue
            seg.set_element(i, self._set_mapping(value, pseudo, ReplacementCategory.ADDRESS, label), 0)

    def _sweep_numbers(self, seg: EdifactSegment) -> None:
        """Uebrige 9-stellige Nummern: IK, LANR oder Beschaeftigtennummer.

        Die Abrechnungspositionsnummer (bis 10 Stellen) steht immer direkt hinter
        der Gruppe Abrechnungscode:Tarifkennzeichen und bleibt unangetastet.
        """
        if not any(re.fullmatch(r"\s*\d{9}\s*", raw) for elem in seg.elements for raw in elem):
            return
        own = {e.pseudonym for e in self.detected_entities.values()}
        for i, elem in enumerate(seg.elements):
            if i and seg.tag.startswith("E") and len(seg.elements[i - 1]) > 1:
                continue  # Positionsnummer
            for c, raw in enumerate(elem):
                value = raw.strip()
                if not re.fullmatch(r"\d{9}", value) or value in own or value == self._MISSING_NUMBER:
                    continue
                if value in self.kassen_iks:
                    continue
                if value in self.practice_iks:
                    seg.set_element(i, self._id(value, ReplacementCategory.PRACTICE_IK, f"Praxis-IK ({seg.tag})"), c)
                else:
                    seg.set_element(i, self._generic_pseudonym(value), c)

    def _anonymize_spec_fields(self, seg: EdifactSegment, line: int) -> None:
        """Segmente, fuer die es ausser der Spezifikation keine Sonderlogik gibt."""
        tag = seg.tag
        if tag in self._PRESCRIPTION_SEGMENTS:
            for i, cat, label in ((0, ReplacementCategory.DOCTOR_BSNR, "Betriebsstättennummer (BSNR in"),
                                  (1, ReplacementCategory.DOCTOR_LANR, "Arztnummer (LANR in")):
                value = seg.get_element(i, 0)
                if value.strip() and value.strip() != self._MISSING_NUMBER:
                    seg.set_element(i, self._id(value, cat, f"{label} {tag})"), 0)
        if tag == "ZHB":  # Geburtsdatum des Kindes: Schluessel:Datum
            birth = seg.get_element(2, 1).strip()
            if re.fullmatch(r"\d{8}", birth):
                seg.set_element(2, self._register_birthdate(birth, "Geburtsdatum des Kindes (ZHB)"), 1)
        if tag == "URI":
            ik = seg.get_element(0, 0).strip()
            if ik:
                self.practice_iks.add(ik)
                seg.set_element(0, self._id(ik, ReplacementCategory.PRACTICE_IK, "Ursprüngliche Praxis-IK (URI)"), 0)
            self._anonymize_invoice_group(seg, 1, "URI")
            self._anonymize_receipt(seg, 3, "Ursprüngliche Belegnummer (URI)")
        if tag == "IBP" and seg.get_element(4, 0).strip():
            name = seg.get_element(4, 0)
            seg.set_element(4, self._set_mapping(
                name, "Musterberater", ReplacementCategory.CONTACT_PERSON, "Name des Beraters (IBP)"), 0)
        if tag in self._CASE_ID_FIELDS:
            i, label = self._CASE_ID_FIELDS[tag]
            if seg.get_element(i, 0).strip():
                seg.set_element(i, self._case_id(seg.get_element(i, 0), label), 0)
        if tag in self._ROUTE_FIELDS_FROM:
            self._anonymize_route(seg, self._ROUTE_FIELDS_FROM[tag])

    def _free_text_fields(self, seg: EdifactSegment) -> Sequence[int]:
        fields = self._FREE_TEXT_FIELDS.get(seg.tag, ())
        if seg.tag == "DIA" and not re.fullmatch(r"[A-Za-z]\d.{0,8}", seg.get_element(0, 0).strip()):
            fields = (0, *fields)  # Text statt ICD-Code im Schluesselfeld
        if seg.tag == "ZHE":  # patientenindividuelle Leitsymptomatik, sonst nur Codes
            fields = [i for i in range(5, len(seg.elements))
                      if re.search(r"[A-Za-zÄÖÜäöüß]{3,}", seg.get_element(i, 0))]
        return fields

    def _anonymize_file_name(self, seg: EdifactSegment, sender: str, pseudo: str) -> None:
        """Logischer Dateiname im UNB (SLnnnnnnS02) enthaelt Stellen 3-8 der Absender-IK."""
        if len(sender) != 9 or len(pseudo) != 9:
            return
        for i in range(3, len(seg.elements)):
            m = re.fullmatch(r"([A-Z]{2})(\d{6})([A-Z]\d{2})", seg.get_element(i, 0).strip())
            if m and m.group(2) == sender[2:8]:
                name = m.group(0)
                seg.set_element(i, self._set_mapping(
                    name, f"{m.group(1)}{pseudo[2:8]}{m.group(3)}",
                    ReplacementCategory.PRACTICE_IK, "Logischer Dateiname (enthält Praxis-IK)"), 0)

    # ------------------------------------------------------------------
    # Hauptlauf
    # ------------------------------------------------------------------

    _BIRTH_QUALIFIERS = ("102", "329", "032")

    def anonymize(self) -> Tuple[str, List[MappingEntry]]:
        """Run anonymization over all parsed segments."""
        last_patient_context = False
        free_text: List[Tuple[EdifactSegment, int, Optional[Sequence[int]], str]] = []

        for line, seg in enumerate(self.segments, start=1):
            tag = seg.tag
            after_inv, self._after_inv = self._after_inv, tag == "INV" or (
                self._after_inv and tag == "URI"
            )

            if tag not in self._KNOWN_SEGMENTS:
                free_text.append((seg, line, None, f"Unbekanntes Segment ({tag}) – bitte vollständig prüfen"))
                continue
            text_fields = self._free_text_fields(seg)
            if text_fields:
                free_text.append((seg, line, text_fields, ""))
            self._anonymize_spec_fields(seg, line)

            # 1. UNB Segment
            if tag == "UNB":
                # Achtung: _discover_institutions() normalisiert mit strip(), hier muss
                # genauso normalisiert werden -- sonst bleibt " 123456789 " im Klartext
                # stehen, waehrend dieselbe IK in REC/FKT ersetzt wird.
                sender_ik = seg.get_element(1, 0).strip()
                if sender_ik in self.practice_iks:
                    pseudo_ik = self._get_or_create_mapping(
                        sender_ik, ReplacementCategory.PRACTICE_IK, "Praxis-IK (UNB Absender)"
                    )
                    seg.set_element(1, pseudo_ik, 0)
                    self._anonymize_file_name(seg, sender_ik, pseudo_ik)

            # 2. FKT Segment
            elif tag == "FKT":
                for elem_idx in range(len(seg.elements)):
                    val = seg.get_element(elem_idx, 0).strip()
                    if val in self.practice_iks:
                        pseudo_ik = self._get_or_create_mapping(
                            val, ReplacementCategory.PRACTICE_IK, "Praxis-IK (FKT)"
                        )
                        seg.set_element(elem_idx, pseudo_ik, 0)

            # 2b. NAM Segment (Praxisname / Anschrift / Kontakt in SLGA)
            elif tag == "NAM":
                self._anonymize_nam(seg)

            # 2c. COM Segment (Telefon / Fax / E-Mail)
            elif tag == "COM":
                self._anonymize_com(seg)

            # 2d. FTX Segment -- erst am Ende, wenn alle Namen der Datei bekannt sind
            elif tag == "FTX":
                free_text.append((seg, line, None, ""))

            # 3. REC Segment
            elif tag == "REC" and self._is_spec_rec(seg):
                self._anonymize_invoice_group(seg, 0, "REC")

            elif tag == "REC":
                ik_le = seg.get_element(0, 0)
                if ik_le:
                    pseudo_ik = self._get_or_create_mapping(
                        ik_le, ReplacementCategory.PRACTICE_IK, "Praxis-IK (REC)"
                    )
                    seg.set_element(0, pseudo_ik, 0)
                rechnr = seg.get_element(1, 0)
                if rechnr:
                    pseudo_rec = self._get_or_create_mapping(
                        rechnr, ReplacementCategory.INVOICE_NUMBER, "Rechnungsnummer (REC)"
                    )
                    seg.set_element(1, pseudo_rec, 0)

            # 4. INV Segment
            elif tag == "INV":
                self._pending_kvnr = None
                self._anonymize_receipt(seg, 3, "Belegnummer (INV)")
                inv_val = seg.get_element(0, 0).strip()
                # Versichertenstatus im zweiten Feld: dann ist das erste Feld laut
                # Spezifikation die Versichertennummer, auch wenn sie fehlerhaft ist.
                is_insured = bool(re.fullmatch(r"\d{5}", seg.get_element(1, 0).strip()))
                if inv_val:
                    if is_insured or re.match(r"^[A-Za-z]\d{7,10}$", inv_val):
                        idx = self._patient_index(inv_val)
                        pseudo_kvnr = self._get_or_create_mapping(
                            inv_val, ReplacementCategory.KVNR, "Versichertennummer (INV)", counter=idx
                        )
                        seg.set_element(0, pseudo_kvnr, 0)
                        self._pending_kvnr = inv_val
                    else:
                        pseudo_inv = self._get_or_create_mapping(
                            inv_val, ReplacementCategory.INVOICE_NUMBER, "Rechnungsnummer (INV)"
                        )
                        seg.set_element(0, pseudo_inv, 0)

            # 5. NAD Segment: Name and Address
            elif tag == "NAD":
                qual = seg.get_element(0, 0).strip()
                birth_field = seg.get_element(2, 0).strip()
                qualified = not birth_field and qual in (
                    "FPR", "LE", "LBO", "VP", "IM", "VN", "PE", "ARZ", "BY", "KTR", "KK"
                )
                if qual and not qualified and (after_inv or re.fullmatch(r"\d{8}", birth_field)):
                    self._anonymize_slla_nad(seg, line)
                    last_patient_context = True
                    continue
                non_empty_indices = [
                    i for i in range(2, len(seg.elements)) if seg.get_element(i, 0).strip()
                ]

                # Practice: NAD+FPR
                if qual in ("FPR", "LE", "LBO"):
                    last_patient_context = False
                    ik = seg.get_element(1, 0)
                    if ik:
                        pseudo_ik = self._get_or_create_mapping(
                            ik, ReplacementCategory.PRACTICE_IK, "Praxis-IK (NAD)"
                        )
                        seg.set_element(1, pseudo_ik, 0)
                    fixed = [
                        ("Musterpraxis Sonnenschein", ReplacementCategory.PRACTICE_NAME, "Praxisname"),
                        ("Musterpraxisweg 1", ReplacementCategory.ADDRESS, "Praxis Strasse"),
                        ("Musterstadt", ReplacementCategory.ADDRESS, "Praxis Ort"),
                    ]
                    for idx_pos, (pseudo, cat, desc) in zip(non_empty_indices, fixed):
                        val = seg.get_element(idx_pos, 0)
                        seg.set_element(idx_pos, self._set_mapping(val, pseudo, cat, desc), 0)
                    for idx_pos in non_empty_indices[3:]:
                        val = seg.get_element(idx_pos, 0)
                        if re.fullmatch(r"\d{5}", val.strip()):
                            seg.set_element(idx_pos, self._set_mapping(val, "00999", ReplacementCategory.ADDRESS, "Praxis PLZ"), 0)

                # Patient: NAD+VP / NAD+IM / NAD+VN / NAD+PE
                elif qual in ("VP", "IM", "VN", "PE"):
                    last_patient_context = True
                    kvnr = seg.get_element(1, 0).strip()
                    name_key = None
                    if non_empty_indices:
                        nach = seg.get_element(non_empty_indices[0], 0).strip()
                        vor = seg.get_element(non_empty_indices[1], 0).strip() if len(non_empty_indices) > 1 else ""
                        name_key = f"name:{nach}|{vor}"
                    idx = self._patient_index(kvnr or None, name_key)
                    if kvnr:
                        seg.set_element(1, self._get_or_create_mapping(
                            kvnr, ReplacementCategory.KVNR, "Versichertennummer (KVNR)", counter=idx
                        ), 0)
                    self._patient_fields(seg, non_empty_indices, idx, "NAD")

                # Doctor: NAD+ARZ / NAD+BY
                elif qual in ("ARZ", "BY"):
                    last_patient_context = False
                    lanr = seg.get_element(1, 0)
                    if lanr.strip():
                        seg.set_element(1, self._id(lanr, ReplacementCategory.DOCTOR_LANR, "Arztnummer (LANR in NAD)"), 0)
                    if non_empty_indices:
                        name_idx = non_empty_indices[0]
                        doc_name = seg.get_element(name_idx, 0)
                        if doc_name.strip() not in self.detected_entities:
                            self._doctor_counter += 1
                        pseudo_doc = self._set_mapping(
                            doc_name, f"Dr. med. Musterarzt_{self._doctor_counter}",
                            ReplacementCategory.DOCTOR_NAME, "Arztname",
                        )
                        seg.set_element(name_idx, pseudo_doc, 0)
                        for extra in non_empty_indices[1:]:
                            seg.set_element(extra, self._generic_pseudonym(seg.get_element(extra, 0)), 0)

                # Kostenträger: NAD+KTR -> KEEP UNCHANGED!
                elif qual in ("KTR", "KK"):
                    last_patient_context = False

                else:
                    last_patient_context = False
                    self._anonymize_unknown_nad(seg, line)

            # 6. DTM Segment (Date)
            elif tag == "DTM":
                qual = seg.get_element(0, 0)
                date_val = seg.get_element(0, 1)
                if not date_val and len(seg.elements) > 1:
                    qual = seg.get_element(0, 0)
                    date_val = seg.get_element(1, 0)

                # Geburtsdatum nur ueber den Qualifier -- oder direkt nach einem
                # Patienten-NAD, wenn das Datum deutlich vor dem Dateidatum liegt.
                # Leistungsdaten (DTM+472 o. ae.) bleiben so erhalten.
                is_birth = qual in self._BIRTH_QUALIFIERS or (
                    last_patient_context and self._looks_like_birthdate(date_val)
                )
                if is_birth and date_val and re.match(r"^\d{8}$", date_val):
                    pseudo_date = self._register_birthdate(date_val, "Geburtsdatum (CCYYMMDD)")
                    if seg.get_element(0, 1):
                        seg.set_element(0, pseudo_date, 1)
                    else:
                        seg.set_element(1, pseudo_date, 0)
                last_patient_context = False

            # 7. BES Segment: laut Spezifikation Betragssummen (bleiben exakt
            #    erhalten), in aelteren Layouts Betriebsstaette und Arzt
            elif tag == "BES":
                for i, cat, label in (
                    (0, ReplacementCategory.DOCTOR_BSNR, "Betriebsstättennummer (BSNR in BES)"),
                    (1, ReplacementCategory.DOCTOR_LANR, "Arztnummer (LANR in BES)"),
                ):
                    value = seg.get_element(i, 0)
                    if value.strip() and not self._is_amount(value):
                        seg.set_element(i, self._id(value, cat, label), 0)

            # 8. EHE Segment (Rezept / Verordnungsnummer)
            elif tag == "EHE":
                belegnr = seg.get_element(0, 0)
                if belegnr and len(belegnr) >= 4 and len(seg.elements[0]) == 1:
                    pseudo_ehe = self._get_or_create_mapping(
                        belegnr,
                        ReplacementCategory.INVOICE_NUMBER,
                        "Verordnungs-/Belegnummer (EHE)",
                        prefix_default="BELEG",
                    )
                    seg.set_element(0, pseudo_ehe, 0)

            if tag not in self._NO_NUMBER_SWEEP:
                self._sweep_numbers(seg)

        for seg, line, fields, reason in free_text:
            if fields is None and reason:
                self._sweep_numbers(seg)
            self._anonymize_free_text(seg, line, fields, reason)

        self._apply_manual_entries()
        anonymized_text = serialize_segments(self.segments)
        return anonymized_text, [e for e in self.detected_entities.values()]
