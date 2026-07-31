"""Database locale delle classificazioni (SQLite).

Struttura a due tabelle, che riflette il fatto che una mail puo' portare piu'
etichette:

  messaggi      una riga per mail, con i dati che non dipendono dall'asse
  assegnazioni  una riga per (mail, asse): la decisione presa su quell'asse
                e se e' gia' stata scritta in Gmail

Tenere l'applicazione a Gmail per asse e' cio' che permette di correggere
l'etichetta di contenuto senza toccare quella del mittente, e viceversa.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import CARTELLA_DATI

SCHEMA = """
CREATE TABLE IF NOT EXISTS messaggi (
    msg_id          TEXT PRIMARY KEY,
    thread_id       TEXT,
    mittente        TEXT,
    dominio         TEXT,
    oggetto         TEXT,
    data_mail       TEXT,
    modello         TEXT,
    classificata_il TEXT NOT NULL,
    -- Testo gia' ripulito, troncato come lo vede il modello. Tenerlo in locale
    -- rende ripetibile il ciclo "cambio le descrizioni e riclassifico" senza
    -- riscaricare nulla da Gmail: resta solo il tempo del modello.
    destinatario    TEXT,
    e_lista         INTEGER DEFAULT 0,
    corpo           TEXT
);
CREATE TABLE IF NOT EXISTS assegnazioni (
    msg_id       TEXT NOT NULL,
    asse         TEXT NOT NULL,
    categoria    TEXT NOT NULL,
    confidenza   REAL NOT NULL DEFAULT 0,
    motivazione  TEXT,
    -- 0 = da scrivere in Gmail
    -- 1 = etichetta applicata
    -- 2 = deliberatamente lasciata senza etichetta (categoria 'Altro')
    applicata    INTEGER NOT NULL DEFAULT 0,
    etichetta_id TEXT,
    PRIMARY KEY (msg_id, asse)
);
CREATE INDEX IF NOT EXISTS idx_msg_dominio   ON messaggi(dominio);
CREATE INDEX IF NOT EXISTS idx_msg_mittente  ON messaggi(mittente);
CREATE INDEX IF NOT EXISTS idx_ass_applicata ON assegnazioni(applicata);
CREATE INDEX IF NOT EXISTS idx_ass_categoria ON assegnazioni(categoria);
"""


@dataclass
class Messaggio:
    msg_id: str
    thread_id: str
    mittente: str
    dominio: str
    oggetto: str
    data_mail: str
    modello: str
    destinatario: str = ""
    e_lista: bool = False
    corpo: str = ""

    def come_dizionario(self) -> dict:
        """Nella forma che si aspetta il classificatore."""
        return {
            "mittente": self.mittente,
            "mittente_completo": self.mittente,
            "dominio": self.dominio,
            "destinatario": self.destinatario,
            "oggetto": self.oggetto,
            "corpo": self.corpo,
            "e_lista": self.e_lista,
        }


@dataclass
class Assegnazione:
    asse: str
    categoria: str
    confidenza: float
    motivazione: str


class Store:
    def __init__(self, percorso: Path | None = None):
        percorso = percorso or (CARTELLA_DATI / "gestiscimail.db")
        percorso.parent.mkdir(parents=True, exist_ok=True)
        self.percorso = percorso
        self.conn = sqlite3.connect(percorso)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        # Colonne aggiunte dopo la prima versione: gli archivi esistenti non
        # le hanno e SQLite non sa fare "ADD COLUMN IF NOT EXISTS".
        presenti = {r[1] for r in self.conn.execute("PRAGMA table_info(messaggi)")}
        for colonna, tipo in (("destinatario", "TEXT"), ("e_lista", "INTEGER DEFAULT 0"),
                              ("corpo", "TEXT")):
            if colonna not in presenti:
                self.conn.execute(f"ALTER TABLE messaggi ADD COLUMN {colonna} {tipo}")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # --- migrazione dal vecchio schema a etichetta singola ------------------

    def migra_se_serve(self, asse_di) -> int:
        """Porta la vecchia tabella `classificazioni` nel nuovo schema.

        `asse_di` e' una funzione categoria -> asse, presa dalla
        configurazione. Lo stato di applicazione viene conservato: le mail gia'
        etichettate in Gmail non vengono rietichettate ne' perdono il
        riferimento, e restano quindi correggibili.
        """
        vecchia = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='classificazioni'"
        ).fetchone()
        if not vecchia:
            return 0
        righe = list(self.conn.execute("SELECT * FROM classificazioni"))
        for r in righe:
            self.conn.execute(
                "INSERT OR IGNORE INTO messaggi (msg_id, thread_id, mittente, dominio,"
                " oggetto, data_mail, modello, classificata_il) VALUES (?,?,?,?,?,?,?,?)",
                (r["msg_id"], r["thread_id"], r["mittente"], r["dominio"],
                 r["oggetto"], r["data_mail"], r["modello"], r["classificata_il"]),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO assegnazioni (msg_id, asse, categoria,"
                " confidenza, motivazione, applicata, etichetta_id)"
                " VALUES (?,?,?,?,?,?,?)",
                (r["msg_id"], asse_di(r["categoria"]), r["categoria"],
                 r["confidenza"], r["motivazione"], r["applicata"], r["etichetta_id"]),
            )
        self.conn.execute("ALTER TABLE classificazioni RENAME TO classificazioni_vecchia")
        self.conn.commit()
        return len(righe)

    # --- scrittura ---------------------------------------------------------

    def salva(self, m: Messaggio, assegnazioni: list[Assegnazione]) -> None:
        """Registra una mail e le decisioni prese sui vari assi.

        Se su un asse la decisione cambia, l'assegnazione torna 'da applicare'
        cosi' che Gmail venga corretto; se resta uguale, lo stato precedente e'
        conservato e non si riscrive niente.
        Gli assi non toccati da questa classificazione restano come sono.
        """
        adesso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.conn.execute(
            "INSERT INTO messaggi (msg_id, thread_id, mittente, dominio, oggetto,"
            " data_mail, modello, classificata_il, destinatario, e_lista, corpo)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(msg_id) DO UPDATE SET modello=excluded.modello,"
            " classificata_il=excluded.classificata_il,"
            # Il corpo si aggiorna solo se ne arriva uno nuovo: cosi' una
            # riclassificazione dalla cache non lo cancella.
            " corpo=COALESCE(NULLIF(excluded.corpo,''), messaggi.corpo),"
            " destinatario=COALESCE(NULLIF(excluded.destinatario,''), messaggi.destinatario),"
            " e_lista=excluded.e_lista",
            (m.msg_id, m.thread_id, m.mittente, m.dominio, m.oggetto,
             m.data_mail, m.modello, adesso, m.destinatario,
             int(m.e_lista), m.corpo),
        )
        for a in assegnazioni:
            self.conn.execute(
                "INSERT INTO assegnazioni (msg_id, asse, categoria, confidenza,"
                " motivazione, applicata) VALUES (?,?,?,?,?,0)"
                " ON CONFLICT(msg_id, asse) DO UPDATE SET"
                "   categoria=excluded.categoria,"
                "   confidenza=excluded.confidenza,"
                "   motivazione=excluded.motivazione,"
                "   applicata=CASE WHEN assegnazioni.categoria = excluded.categoria"
                "     THEN assegnazioni.applicata ELSE 0 END",
                (m.msg_id, a.asse, a.categoria, a.confidenza, a.motivazione),
            )
        self.conn.commit()

    def segna_applicata(self, msg_id: str, asse: str, etichetta_id: str) -> None:
        self.conn.execute(
            "UPDATE assegnazioni SET applicata=1, etichetta_id=?"
            " WHERE msg_id=? AND asse=?",
            (etichetta_id, msg_id, asse),
        )
        self.conn.commit()

    def segna_senza_etichetta(self, chiavi: list[tuple[str, str]]) -> None:
        """Chiude la partita per le assegnazioni che di proposito non si applicano."""
        self.conn.executemany(
            "UPDATE assegnazioni SET applicata=2"
            " WHERE msg_id=? AND asse=? AND applicata=0",
            chiavi,
        )
        self.conn.commit()

    # --- lettura -----------------------------------------------------------

    def da_addestrare(self, tutto: bool = False, dal_momento: str = "",
                      forza: bool = False) -> list[sqlite3.Row]:
        """Messaggi su cui il modello deve ancora pronunciarsi.

        Tre modi, dal piu' stretto al piu' largo:

        - normale: solo chi non ha una decisione sull'asse contenuto;
        - `tutto`: anche chi ce l'ha, ma l'ha presa PRIMA dell'ultima modifica
          alla configurazione, quindi con criteri ormai superati;
        - `forza`: proprio tutti, anche le decisioni gia' aggiornate.

        La forma con `tutto` e' quella utile nella pratica: e' riprendibile
        dopo un'interruzione (cio' che e' gia' stato rifatto porta una data
        piu' recente della configurazione, quindi viene saltato) ed evita di
        ripetere lavoro quando si ritocca una descrizione.
        """
        if forza:
            return list(self.conn.execute(
                "SELECT * FROM messaggi ORDER BY data_mail DESC"))
        manca = ("msg_id NOT IN (SELECT msg_id FROM assegnazioni"
                 " WHERE asse='contenuto')")
        if tutto and dal_momento:
            return list(self.conn.execute(
                f"SELECT * FROM messaggi WHERE {manca} OR classificata_il < ?"
                " ORDER BY data_mail DESC", (dal_momento,)))
        if tutto:
            return list(self.conn.execute(
                "SELECT * FROM messaggi ORDER BY data_mail DESC"))
        return list(self.conn.execute(
            f"SELECT * FROM messaggi WHERE {manca} ORDER BY data_mail DESC"))

    def stato_cache(self) -> tuple[int, int]:
        """(messaggi totali, quanti hanno il testo salvato in locale)."""
        tot = self.conn.execute("SELECT COUNT(*) FROM messaggi").fetchone()[0]
        con = self.conn.execute(
            "SELECT COUNT(*) FROM messaggi WHERE corpo IS NOT NULL AND corpo <> ''"
        ).fetchone()[0]
        return tot, con

    def messaggi_senza_asse(self, asse: str) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM messaggi WHERE msg_id NOT IN"
            " (SELECT msg_id FROM assegnazioni WHERE asse=?)", (asse,)
        ))

    def assegna(self, msg_id: str, a: Assegnazione) -> None:
        """Scrive una singola assegnazione, con le stesse regole di `salva`."""
        self.conn.execute(
            "INSERT INTO assegnazioni (msg_id, asse, categoria, confidenza,"
            " motivazione, applicata) VALUES (?,?,?,?,?,0)"
            " ON CONFLICT(msg_id, asse) DO UPDATE SET"
            "   categoria=excluded.categoria,"
            "   confidenza=excluded.confidenza,"
            "   motivazione=excluded.motivazione,"
            "   applicata=CASE WHEN assegnazioni.categoria = excluded.categoria"
            "     THEN assegnazioni.applicata ELSE 0 END",
            (msg_id, a.asse, a.categoria, a.confidenza, a.motivazione),
        )

    def commit(self) -> None:
        self.conn.commit()

    def gia_classificati(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT msg_id FROM messaggi")}

    def da_applicare(self) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT a.*, m.mittente, m.oggetto, m.dominio FROM assegnazioni a"
            " JOIN messaggi m USING (msg_id) WHERE a.applicata=0"
            " ORDER BY m.data_mail DESC"
        ))

    def tutte(self) -> list[sqlite3.Row]:
        """Una riga per assegnazione, con i dati del messaggio."""
        return list(self.conn.execute(
            "SELECT a.*, m.mittente, m.dominio, m.oggetto, m.data_mail"
            " FROM assegnazioni a JOIN messaggi m USING (msg_id)"
            " ORDER BY m.data_mail DESC"
        ))

    def per_messaggio(self, limite: int = 50, categoria: str | None = None,
                      solo_pendenti: bool = False) -> list[dict]:
        """Le mail con TUTTE le loro etichette raggruppate insieme."""
        dove = ["1=1"]
        par: list = []
        if solo_pendenti:
            dove.append("EXISTS (SELECT 1 FROM assegnazioni x WHERE x.msg_id=m.msg_id"
                        " AND x.applicata=0)")
        if categoria:
            dove.append("EXISTS (SELECT 1 FROM assegnazioni y WHERE y.msg_id=m.msg_id"
                        " AND y.categoria=?)")
            par.append(categoria)
        righe = list(self.conn.execute(
            f"SELECT * FROM messaggi m WHERE {' AND '.join(dove)}"
            f" ORDER BY m.data_mail DESC LIMIT ?", (*par, limite)
        ))
        fuori = []
        for m in righe:
            ass = list(self.conn.execute(
                "SELECT * FROM assegnazioni WHERE msg_id=? ORDER BY asse", (m["msg_id"],)
            ))
            fuori.append({"messaggio": m, "assegnazioni": ass})
        return fuori

    def msg_id_per_categoria(self, categorie: list[str]) -> set[str]:
        segni = ",".join("?" * len(categorie))
        return {r[0] for r in self.conn.execute(
            f"SELECT msg_id FROM assegnazioni WHERE categoria IN ({segni})", categorie
        )}

    def msg_id_per_dominio(self, frammenti: list[str]) -> set[str]:
        clausole = " OR ".join(["mittente LIKE '%'||?||'%'"] * len(frammenti))
        return {r[0] for r in self.conn.execute(
            f"SELECT msg_id FROM messaggi WHERE {clausole}",
            [f.lower() for f in frammenti],
        )}

    def svuota(self) -> int:
        n = self.conn.execute("SELECT COUNT(*) FROM messaggi").fetchone()[0]
        self.conn.execute("DELETE FROM assegnazioni")
        self.conn.execute("DELETE FROM messaggi")
        self.conn.commit()
        return n

    def conteggio_categorie(self) -> list[tuple[str, str, int]]:
        return [(r["asse"], r["categoria"], r["n"]) for r in self.conn.execute(
            "SELECT asse, categoria, COUNT(*) AS n FROM assegnazioni"
            " GROUP BY asse, categoria ORDER BY asse, n DESC"
        )]

    def totali(self) -> tuple[int, int, int, int]:
        """(messaggi, assegnazioni, applicate, lasciate senza etichetta)."""
        m = self.conn.execute("SELECT COUNT(*) FROM messaggi").fetchone()[0]
        r = self.conn.execute(
            "SELECT COUNT(*) AS tot, COALESCE(SUM(applicata=1),0) AS app,"
            " COALESCE(SUM(applicata=2),0) AS senza FROM assegnazioni"
        ).fetchone()
        return m, r["tot"], r["app"], r["senza"]
