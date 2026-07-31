"""Caricamento e validazione dei file di configurazione."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import yaml

RADICE = Path(__file__).resolve().parent.parent
CARTELLA_CONFIG = RADICE / "config"
CARTELLA_DATI = RADICE / "data"

# Le due dimensioni indipendenti della classificazione.
# "mittente" risponde a CHI ha scritto, e si decide confrontando il dominio.
# "contenuto" risponde a DI COSA si tratta, e lo decide il modello.
# Una mail riceve al massimo un'etichetta per asse: tenerli separati e' cio'
# che permette le etichette multiple senza far esplodere le combinazioni che
# il modello deve valutare.
ASSE_MITTENTE = "mittente"
ASSE_CONTENUTO = "contenuto"
ASSI = (ASSE_MITTENTE, ASSE_CONTENUTO)


@dataclass(frozen=True)
class Categoria:
    nome: str
    descrizione: str
    esempi: list[str] = field(default_factory=list)
    # Nome esatto dell'etichetta in Gmail. Se assente si usa prefisso + nome.
    # Tenerlo separato da `nome` permette di riorganizzare le etichette in
    # Gmail (rinominarle, annidarle sotto un genitore) senza invalidare
    # l'archivio locale, che continua a ragionare sul nome interno.
    etichetta: str | None = None
    # Dimensione a cui appartiene la categoria. Una mail riceve al massimo
    # un'etichetta per asse, ma puo' averne una per ciascuno: un pagamento
    # bancario e' "Banca/LaBanca" (chi) piu' "Banca/Conferma pagamenti"
    # (che cosa). Gli assi sono indipendenti e non competono fra loro.
    asse: str = ASSE_CONTENUTO
    # Mittenti che identificano questa categoria: domini, oppure indirizzi
    # completi (riconosciuti dalla @). Vuoto = categoria decisa dal contenuto.
    domini: tuple[str, ...] = ()
    # Se True, il solo mittente basta: il modello non viene nemmeno interpellato.
    deciso_dal_dominio: bool = False

    @property
    def indirizzi(self) -> tuple[str, ...]:
        return tuple(d for d in self.domini if "@" in d)

    @property
    def solo_domini(self) -> tuple[str, ...]:
        return tuple(d for d in self.domini if "@" not in d)


@dataclass(frozen=True)
class Config:
    categorie: list[Categoria]
    prefisso: str
    fallback: str
    senza_etichetta: frozenset[str]
    impostazioni: dict

    @property
    def nomi_categorie(self) -> list[str]:
        return [c.nome for c in self.categorie]

    def etichetta_gmail(self, categoria: str) -> str:
        """Nome dell'etichetta in Gmail per una categoria interna."""
        for c in self.categorie:
            if c.nome == categoria:
                return c.etichetta or f"{self.prefisso}{categoria}"
        return f"{self.prefisso}{categoria}"

    def per_asse(self, asse: str) -> list[Categoria]:
        return [c for c in self.categorie if c.asse == asse]

    def asse_di(self, categoria: str) -> str:
        for c in self.categorie:
            if c.nome == categoria:
                return c.asse
        return ASSE_CONTENUTO  # il fallback 'Incerto' vive sull'asse contenuto

    def categoria_per_mittente(self, indirizzo: str, dominio: str = "") -> Categoria | None:
        """Categoria che rivendica questo mittente.

        Le voci di `domini` che contengono una @ sono indirizzi completi e
        vengono confrontate per intero. Servono quando un dominio NON e'
        attribuibile a un solo mittente: una societa' di sondaggi scrive per
        conto di clienti diversi, quindi di lei si puo' rivendicare solo
        l'indirizzo preciso, non tutto il dominio.

        Il confronto sui domini vale anche per i sottodomini
        ('news.poste.it' -> poste.it) ma non per i suffissi arbitrari:
        'ilpost.it' non finisce in 'poste.it'.

        L'indirizzo esatto ha la precedenza sul dominio; fra due domini vince
        il piu' specifico.
        """
        indirizzo = (indirizzo or "").strip().lower()
        dominio = (dominio or indirizzo.rpartition("@")[2]).strip().lower().rstrip(".")

        candidate = self.per_asse(ASSE_MITTENTE)
        if indirizzo:
            for c in candidate:
                if indirizzo in c.indirizzi:
                    return c
        if not dominio:
            return None
        migliore: tuple[int, Categoria] | None = None
        for c in candidate:
            for d in c.solo_domini:
                if dominio == d or dominio.endswith("." + d):
                    if migliore is None or len(d) > migliore[0]:
                        migliore = (len(d), c)
        return migliore[1] if migliore else None

    def candidate_contenuto(self, indirizzo: str, dominio: str = "") -> list[Categoria]:
        """Categorie di contenuto valutabili per questo mittente.

        Sono quelle senza vincolo di dominio, piu' quelle che un vincolo ce
        l'hanno e lo soddisfano: "accessi google" e' pertinente solo se la mail
        arriva davvero da Google, ma poi e' il contenuto a decidere se ci
        rientra.
        """
        indirizzo = (indirizzo or "").strip().lower()
        dominio = (dominio or indirizzo.rpartition("@")[2]).strip().lower().rstrip(".")
        fuori = []
        for c in self.per_asse(ASSE_CONTENUTO):
            if not c.domini:
                fuori.append(c)
                continue
            if indirizzo in c.indirizzi or any(
                dominio == d or dominio.endswith("." + d) for d in c.solo_domini
            ):
                fuori.append(c)
        return fuori

    def produce_etichetta(self, categoria: str) -> bool:
        """False per le categorie che esistono solo come decisione del modello.

        Servono a dare al modello una via d'uscita esplicita ('Altro') invece
        di costringerlo a incasellare a forza ogni mail. La mail viene
        registrata nel database ma in Gmail non succede niente.
        """
        return categoria not in self.senza_etichetta

    @property
    def tutte_etichette_gmail(self) -> list[str]:
        return [
            self.etichetta_gmail(n)
            for n in self.nomi_categorie + [self.fallback]
            if self.produce_etichetta(n)
        ]


def istante_configurazione(cartella: Path | None = None) -> str:
    """Quando la configurazione e' stata toccata l'ultima volta, in UTC ISO.

    Serve a capire quali decisioni sono piu' vecchie delle regole con cui
    andrebbero prese. Confrontabile per stringa con `classificata_il`, che ha
    lo stesso formato.
    """
    cartella = cartella or CARTELLA_CONFIG
    istanti = [
        f.stat().st_mtime
        for f in (cartella / "categories.yaml", cartella / "settings.yaml")
        if f.exists()
    ]
    if not istanti:
        return ""
    return (
        datetime.fromtimestamp(max(istanti), tz=timezone.utc)
        .isoformat(timespec="seconds")
    )


def _leggi_yaml(percorso: Path) -> dict:
    if not percorso.exists():
        # La configurazione reale non e' versionata apposta: descrive quali
        # servizi usa chi la scrive. Chi clona il repository trova solo
        # l'esempio, quindi vale la pena dirgli cosa fare invece di lasciarlo
        # davanti a un file mancante.
        esempio = percorso.with_suffix(".example.yaml")
        if esempio.exists():
            raise FileNotFoundError(
                f"Manca {percorso.name}. Crealo copiando l'esempio:\n"
                f"  copy {esempio}  {percorso}\n"
                f"(su Linux o macOS: cp)\n"
                "Poi apri il file e sostituisci i domini segnaposto con quelli "
                "dei servizi che segui davvero."
            )
        raise FileNotFoundError(f"File di configurazione mancante: {percorso}")
    with percorso.open(encoding="utf-8") as f:
        dati = yaml.safe_load(f)
    if not isinstance(dati, dict):
        raise ValueError(f"{percorso} non contiene una mappa YAML valida")
    return dati


def carica(cartella: Path | None = None) -> Config:
    cartella = cartella or CARTELLA_CONFIG
    cat_raw = _leggi_yaml(cartella / "categories.yaml")
    imp = _leggi_yaml(cartella / "settings.yaml")

    voci = cat_raw.get("categorie") or []
    if not voci:
        raise ValueError("categories.yaml: la lista 'categorie' e' vuota")

    categorie: list[Categoria] = []
    visti: set[str] = set()
    for i, v in enumerate(voci):
        nome = str(v.get("nome", "")).strip()
        if not nome:
            raise ValueError(f"categories.yaml: categoria #{i + 1} senza 'nome'")
        if nome in visti:
            raise ValueError(f"categories.yaml: nome di categoria duplicato: {nome}")
        # `nome` e' l'identificatore interno: finisce nel database e in
        # --solo-categoria, quindi resta piatto. La gerarchia con '/' va
        # semmai in `etichetta`, che e' il nome visibile in Gmail.
        if "/" in nome:
            raise ValueError(
                f"categories.yaml: '{nome}' contiene '/'. Il nome interno deve "
                "essere piatto; per annidare l'etichetta in Gmail usa il campo "
                "'etichetta', es. etichetta: \"Banca/Paypal\"."
            )
        visti.add(nome)
        domini = tuple(
            str(d).strip().lower().lstrip("@") for d in (v.get("domini") or [])
        )
        deciso = bool(v.get("deciso_dal_dominio", False))
        if deciso and not domini:
            raise ValueError(
                f"categories.yaml: '{nome}' ha deciso_dal_dominio ma nessun dominio"
            )
        etichetta = v.get("etichetta")
        # Chi si decide dal solo dominio sta sull'asse del mittente; tutto il
        # resto descrive un contenuto. L'asse resta comunque dichiarabile a
        # mano se serve un'eccezione.
        asse = str(v.get("asse") or
                   (ASSE_MITTENTE if deciso else ASSE_CONTENUTO)).strip()
        if asse not in ASSI:
            raise ValueError(
                f"categories.yaml: '{nome}' ha asse '{asse}', "
                f"ammessi solo: {', '.join(ASSI)}"
            )
        categorie.append(
            Categoria(
                nome=nome,
                descrizione=" ".join(str(v.get("descrizione", "")).split()),
                esempi=[str(e) for e in (v.get("esempi") or [])],
                etichetta=str(etichetta).strip() if etichetta else None,
                asse=asse,
                domini=domini,
                deciso_dal_dominio=deciso,
            )
        )

    # Due categorie che puntano alla stessa etichetta Gmail sarebbero
    # indistinguibili nella casella, e il ciclo di riclassificazione
    # toglierebbe e rimetterebbe la stessa etichetta all'infinito.
    prefisso_cfg = str(cat_raw.get("prefisso", "AI/"))
    etichette: dict[str, str] = {}
    for c in categorie:
        e = c.etichetta or f"{prefisso_cfg}{c.nome}"
        if e in etichette:
            raise ValueError(
                f"categories.yaml: l'etichetta Gmail '{e}' e' usata sia da "
                f"'{etichette[e]}' sia da '{c.nome}'"
            )
        etichette[e] = c.nome

    # Uno stesso dominio assegnato a due categorie renderebbe la
    # classificazione dipendente dall'ordine: meglio accorgersene subito.
    proprietario: dict[str, str] = {}
    for c in categorie:
        for d in c.domini:
            if d in proprietario:
                raise ValueError(
                    f"categories.yaml: il dominio '{d}' e' assegnato sia a "
                    f"'{proprietario[d]}' sia a '{c.nome}'"
                )
            proprietario[d] = c.nome

    fallback = str(cat_raw.get("fallback", "Incerto")).strip()
    if fallback in visti:
        raise ValueError(
            f"categories.yaml: '{fallback}' e' usato sia come categoria che come fallback"
        )

    senza = {str(n).strip() for n in (cat_raw.get("categorie_senza_etichetta") or [])}
    ignote = senza - visti - {fallback}
    if ignote:
        raise ValueError(
            "categories.yaml: 'categorie_senza_etichetta' nomina categorie "
            f"che non esistono: {', '.join(sorted(ignote))}"
        )
    if not visti - senza:
        raise ValueError(
            "categories.yaml: tutte le categorie sono in "
            "'categorie_senza_etichetta', nessuna mail verrebbe mai etichettata"
        )

    return Config(
        categorie=categorie,
        prefisso=str(cat_raw.get("prefisso", "AI/")),
        fallback=fallback,
        senza_etichetta=frozenset(senza),
        impostazioni=imp,
    )
