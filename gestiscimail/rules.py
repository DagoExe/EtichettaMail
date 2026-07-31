"""Estrazione di regole deterministiche dalle classificazioni del modello.

E' il ponte fra le due fasi del sistema. Il modello locale capisce il contenuto
ma richiede il PC acceso; i filtri di Gmail girano gratis sui server di Google
ma sanno solo confrontare mittente e testo. Qui si cerca, nelle decisioni gia'
prese dal modello, quali sono esprimibili come regola su mittente.

Una regola viene proposta solo se e' sia FREQUENTE (abbastanza mail a supporto)
sia COERENTE (quasi tutte quelle mail nella stessa categoria). Un mittente che
manda a volte fatture e a volte promozioni non produce nessuna regola: resta
lavoro per il modello.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass

from .config import ASSE_CONTENUTO, Config


@dataclass
class Regola:
    tipo: str          # "dominio" | "indirizzo"
    valore: str        # "example.com" oppure "tizio@example.com"
    categoria: str
    supporto: int      # mail totali viste da questo mittente
    concordi: int      # quante hanno la categoria scelta
    esempi: list[str]  # oggetti di esempio
    # "configurazione" = dominio dichiarato in categories.yaml, quindi certo
    # per definizione; "osservazione" = dedotto dalle decisioni del modello.
    origine: str = "osservazione"

    @property
    def purezza(self) -> float:
        if self.origine == "configurazione":
            return 1.0
        return self.concordi / self.supporto if self.supporto else 0.0

    @property
    def criterio_gmail(self) -> str:
        """Valore per il campo 'from' di un filtro Gmail."""
        return f"@{self.valore}" if self.tipo == "dominio" else self.valore

    def __str__(self) -> str:
        if self.origine == "configurazione":
            prova = "da categories.yaml"
            if self.supporto:
                prova += f", {self.supporto} mail viste"
        else:
            prova = f"{self.concordi}/{self.supporto}, purezza {self.purezza:.0%}"
        return f"{self.criterio_gmail:<42} -> {self.categoria:<22} ({prova})"


def da_configurazione(cfg: Config, righe=None) -> list[Regola]:
    """Regole ricavate dai domini dichiarati in categories.yaml.

    Sono certe per costruzione: quelle categorie sono gia' assegnate in base al
    solo mittente, quindi il filtro Gmail fa esattamente cio' che fa il
    programma. Non serve aspettare di aver classificato abbastanza posta.

    Sono escluse le categorie che hanno domini ma non `deciso_dal_dominio`
    (es. "accessi google"): li' il dominio non basta, decide il contenuto, e un
    filtro etichetterebbe anche le mail sbagliate.
    """
    # Ogni mail compare una volta per asse: contare le righe la conterebbe
    # due volte. I conteggi qui servono solo a dare la misura del supporto,
    # quindi vanno fatti sui messaggi distinti.
    visti: Counter = Counter()
    per_indirizzo: Counter = Counter()
    if righe is not None:
        gia: set = set()
        for r in righe:
            if r["msg_id"] in gia:
                continue
            gia.add(r["msg_id"])
            visti[(r["dominio"] or "").lower()] += 1
            per_indirizzo[(r["mittente"] or "").lower()] += 1

    regole = []
    for c in cfg.categorie:
        if not c.deciso_dal_dominio:
            continue
        for d in c.solo_domini:
            quante = sum(n for dom, n in visti.items()
                         if dom == d or dom.endswith("." + d))
            regole.append(
                Regola("dominio", d, c.nome, quante, quante, [],
                       origine="configurazione")
            )
        for a in c.indirizzi:
            quante = per_indirizzo.get(a, 0)
            regole.append(
                Regola("indirizzo", a, c.nome, quante, quante, [],
                       origine="configurazione")
            )
    return regole


def estrai(righe, cfg: Config) -> list[Regola]:
    """Deriva regole NUOVE dalle righe del database delle classificazioni.

    Serve a scoprire cio' che la configurazione non sa ancora: corrieri
    ricorrenti, servizi che mandano sempre lo stesso tipo di mail, e domini
    aggiuntivi usati dai servizi gia' noti.
    """
    par = cfg.impostazioni.get("regole", {})
    supporto_min = int(par.get("supporto_minimo", 3))
    purezza_min = float(par.get("purezza_minima", 0.85))
    per_indirizzo = bool(par.get("regole_per_indirizzo", True))
    generici = {d.lower() for d in (par.get("domini_generici") or [])}

    per_dominio: dict[str, Counter] = defaultdict(Counter)
    per_mittente: dict[str, Counter] = defaultdict(Counter)
    oggetti: dict[str, list[str]] = defaultdict(list)

    for r in righe:
        categoria = r["categoria"]
        # L'asse del mittente e' gia' interamente descritto dai domini in
        # configurazione: dedurne regole sarebbe un doppione. Qui si scopre
        # solo cio' che il modello ha deciso sul contenuto.
        if r["asse"] != ASSE_CONTENUTO:
            continue
        # Il fallback raccoglie le mail su cui il modello non era sicuro, e le
        # categorie senza etichetta significano "non fare niente": ne' le une
        # ne' le altre possono fondare una regola automatica.
        if categoria == cfg.fallback or not cfg.produce_etichetta(categoria):
            continue
        dominio = (r["dominio"] or "").lower()
        mittente = (r["mittente"] or "").lower()
        if not dominio or not mittente:
            continue
        # Gia' coperto da un mittente dichiarato: la regola esiste per
        # configurazione, ripeterla come "scoperta" sarebbe un doppione.
        nota = cfg.categoria_per_mittente(mittente, dominio)
        if nota is not None and nota.deciso_dal_dominio:
            continue
        per_dominio[dominio][categoria] += 1
        per_mittente[mittente][categoria] += 1
        if len(oggetti[mittente]) < 3:
            oggetti[mittente].append(r["oggetto"] or "")
        if len(oggetti[dominio]) < 3:
            oggetti[dominio].append(r["oggetto"] or "")

    regole: list[Regola] = []
    domini_coperti: set[str] = set()

    for dominio, conteggi in per_dominio.items():
        if dominio in generici:
            continue
        totale = sum(conteggi.values())
        categoria, quante = conteggi.most_common(1)[0]
        if totale >= supporto_min and quante / totale >= purezza_min:
            regole.append(
                Regola("dominio", dominio, categoria, totale, quante, oggetti[dominio])
            )
            domini_coperti.add(dominio)

    if per_indirizzo:
        for mittente, conteggi in per_mittente.items():
            dominio = mittente.rpartition("@")[2]
            # Se il dominio ha gia' una regola, quella sul singolo indirizzo
            # sarebbe ridondante (a meno che dissenta, ma in quel caso la
            # purezza del dominio non avrebbe passato la soglia).
            if dominio in domini_coperti:
                continue
            totale = sum(conteggi.values())
            categoria, quante = conteggi.most_common(1)[0]
            if totale >= supporto_min and quante / totale >= purezza_min:
                regole.append(
                    Regola("indirizzo", mittente, categoria, totale, quante,
                           oggetti[mittente])
                )

    regole.sort(key=lambda r: (-r.supporto, r.categoria, r.valore))
    return regole


def copertura(regole: list[Regola], righe) -> tuple[int, int]:
    """Quante mail del corpus sarebbero state etichettate dalle sole regole.

    Serve a rispondere alla domanda pratica: 'quanto lavoro passa a Google?'
    Il confronto sui domini tiene conto dei sottodomini, come i filtri Gmail.
    """
    domini = {r.valore for r in regole if r.tipo == "dominio"}
    indirizzi = {r.valore for r in regole if r.tipo == "indirizzo"}
    # Si contano i MESSAGGI, non le assegnazioni: con due assi ogni mail
    # compare piu' volte e la percentuale risulterebbe falsata.
    visti: set = set()
    coperte = 0
    for r in righe:
        if r["msg_id"] in visti:
            continue
        visti.add(r["msg_id"])
        dom = (r["dominio"] or "").lower()
        if (r["mittente"] or "").lower() in indirizzi or any(
            dom == d or dom.endswith("." + d) for d in domini
        ):
            coperte += 1
    return coperte, len(visti)
