"""Generazione del file di filtri importabile in Gmail.

Gmail esporta e importa i filtri in un formato Atom con estensioni Google Apps.
Importando questo file (Impostazioni -> Filtri e indirizzi bloccati ->
Importa filtri) le regole diventano attive sui server di Google: da quel
momento le mail nuove vengono etichettate da sole, gratis e senza PC acceso.

Nota: i filtri si applicano alla posta IN ARRIVO. Per lo storico c'e' la
casella "Applica anche alle conversazioni corrispondenti" nella schermata di
importazione di Gmail.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

from .config import Config
from .rules import Regola

NS_ATOM = "http://www.w3.org/2005/Atom"
NS_APPS = "http://schemas.google.com/apps/2006"


def _proprieta(genitore: ET.Element, nome: str, valore: str) -> None:
    ET.SubElement(genitore, f"{{{NS_APPS}}}property", {"name": nome, "value": valore})


def genera_xml(regole: list[Regola], cfg: Config) -> str:
    ET.register_namespace("", NS_ATOM)
    ET.register_namespace("apps", NS_APPS)

    adesso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    feed = ET.Element(f"{{{NS_ATOM}}}feed")
    ET.SubElement(feed, f"{{{NS_ATOM}}}title").text = "Mail Filters"
    ET.SubElement(feed, f"{{{NS_ATOM}}}id").text = "tag:gestiscimail,2026:filters"
    ET.SubElement(feed, f"{{{NS_ATOM}}}updated").text = adesso
    autore = ET.SubElement(feed, f"{{{NS_ATOM}}}author")
    ET.SubElement(autore, f"{{{NS_ATOM}}}name").text = "GestisciMail"

    for i, regola in enumerate(regole):
        voce = ET.SubElement(feed, f"{{{NS_ATOM}}}entry")
        ET.SubElement(voce, f"{{{NS_ATOM}}}category", {"term": "filter"})
        ET.SubElement(voce, f"{{{NS_ATOM}}}title").text = "Mail Filter"
        ET.SubElement(voce, f"{{{NS_ATOM}}}id").text = (
            f"tag:gestiscimail,2026:filter:{i}"
        )
        ET.SubElement(voce, f"{{{NS_ATOM}}}updated").text = adesso
        ET.SubElement(voce, f"{{{NS_ATOM}}}content").text = (
            f"{regola.concordi}/{regola.supporto} mail classificate cosi' dal modello"
        )
        _proprieta(voce, "from", regola.criterio_gmail)
        _proprieta(voce, "label", cfg.etichetta_gmail(regola.categoria))
        # Un mittente riconosciuto e classificato non deve finire nello spam
        # per un falso positivo del filtro antispam.
        _proprieta(voce, "shouldNeverSpam", "true")
        _proprieta(voce, "sizeOperator", "s_sl")
        _proprieta(voce, "sizeUnit", "s_smb")

    ET.indent(feed, space="  ")
    return (
        "<?xml version='1.0' encoding='UTF-8'?>\n"
        + ET.tostring(feed, encoding="unicode")
        + "\n"
    )


def scrivi(regole: list[Regola], cfg: Config, destinazione: Path) -> Path:
    destinazione.parent.mkdir(parents=True, exist_ok=True)
    destinazione.write_text(genera_xml(regole, cfg), encoding="utf-8")
    return destinazione
