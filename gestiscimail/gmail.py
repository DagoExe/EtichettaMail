"""Accesso a Gmail: autenticazione OAuth, lettura messaggi, creazione etichette.

Lo scope richiesto e' `gmail.modify`: legge e applica etichette, ma NON puo'
cancellare messaggi in modo definitivo. E' il minimo necessario per il compito.
"""

from __future__ import annotations

import base64
import html
import re
from dataclasses import dataclass
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from .config import CARTELLA_DATI

# gmail.modify: legge le mail e applica etichette, ma NON puo' cancellare
# nulla in modo definitivo.
# gmail.settings.basic: serve solo a leggere e gestire i filtri. Senza, i
# filtri si possono soltanto esportare in XML e importare a mano da Gmail.
SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.settings.basic",
]
FILE_CREDENZIALI = CARTELLA_DATI / "credentials.json"
FILE_TOKEN = CARTELLA_DATI / "token.json"


class ErroreAuth(Exception):
    pass


def autentica(credenziali: Path | None = None, token: Path | None = None,
              rinnova: bool = False):
    """Restituisce un servizio Gmail autenticato, aprendo il browser se serve."""
    credenziali = credenziali or FILE_CREDENZIALI
    token = token or FILE_TOKEN
    token.parent.mkdir(parents=True, exist_ok=True)

    if rinnova and token.exists():
        token.unlink()

    creds = None
    if token.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token), SCOPES)
        except ValueError:
            token.unlink()  # token corrotto o con scope diversi: si rifa'
            creds = None
        # Un token creato quando servivano meno permessi resta "valido" ma
        # fallisce sulle chiamate nuove, con errori poco leggibili. Meglio
        # accorgersene qui e rifare l'autorizzazione.
        if creds and not set(SCOPES).issubset(set(creds.scopes or [])):
            mancanti = sorted(set(SCOPES) - set(creds.scopes or []))
            print("L'autorizzazione salvata non copre tutti i permessi richiesti.")
            print(f"Mancano: {', '.join(m.rsplit('/', 1)[-1] for m in mancanti)}")
            print("Si riapre il browser per aggiornarla.\n")
            token.unlink()
            creds = None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not credenziali.exists():
                raise ErroreAuth(
                    f"Manca il file {credenziali}.\n"
                    "Va creato una volta sola dalla Google Cloud Console: "
                    "vedi la sezione 'Configurazione OAuth' nel README."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(credenziali), SCOPES)
            creds = flow.run_local_server(port=0)
        token.write_text(creds.to_json(), encoding="utf-8")

    return build("gmail", "v1", credentials=creds, cache_discovery=False)


# --- estrazione del contenuto ---------------------------------------------

_TAG = re.compile(r"<[^>]+>")
_SPAZI = re.compile(r"[ \t\r\f\v]+")
_RIGHE = re.compile(r"\n{3,}")


def _decodifica(dati: str) -> str:
    return base64.urlsafe_b64decode(dati.encode("ascii")).decode("utf-8", errors="replace")


def _html_a_testo(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", s)
    return html.unescape(_TAG.sub(" ", s))


def _estrai_corpo(payload: dict) -> str:
    """Cerca il testo del messaggio, preferendo text/plain a text/html."""
    plain: list[str] = []
    ricco: list[str] = []

    def visita(parte: dict) -> None:
        mime = parte.get("mimeType", "")
        dati = parte.get("body", {}).get("data")
        if dati:
            if mime == "text/plain":
                plain.append(_decodifica(dati))
            elif mime == "text/html":
                ricco.append(_html_a_testo(_decodifica(dati)))
        for sotto in parte.get("parts", []) or []:
            visita(sotto)

    visita(payload)
    testo = "\n".join(plain) if plain else "\n".join(ricco)
    testo = _SPAZI.sub(" ", testo)
    # Le firme automatiche e i disclaimer legali non aiutano a classificare.
    testo = re.sub(r"(?im)^\s*(-{2,}|_{3,})\s*$.*", "", testo, count=1, flags=re.S)
    return _RIGHE.sub("\n\n", testo).strip()


@dataclass
class Mail:
    msg_id: str
    thread_id: str
    mittente: str            # solo indirizzo, minuscolo
    mittente_completo: str   # "Nome <indirizzo>"
    dominio: str
    destinatario: str
    oggetto: str
    data: str                # ISO 8601, stringa vuota se non parsabile
    corpo: str
    e_lista: bool

    def come_dizionario(self) -> dict:
        return {
            "mittente": self.mittente,
            "mittente_completo": self.mittente_completo,
            "dominio": self.dominio,
            "destinatario": self.destinatario,
            "oggetto": self.oggetto,
            "corpo": self.corpo,
            "e_lista": self.e_lista,
        }


class ClientGmail:
    def __init__(self, servizio):
        self.s = servizio
        self._cache_etichette: dict[str, str] | None = None

    # --- lettura -----------------------------------------------------------

    def elenca_id(self, query: str, massimo: int) -> list[str]:
        ids: list[str] = []
        pagina = None
        while len(ids) < massimo:
            risposta = (
                self.s.users()
                .messages()
                .list(
                    userId="me",
                    q=query,
                    pageToken=pagina,
                    maxResults=min(500, massimo - len(ids)),
                )
                .execute()
            )
            ids.extend(m["id"] for m in risposta.get("messages", []))
            pagina = risposta.get("nextPageToken")
            if not pagina:
                break
        return ids[:massimo]

    def leggi(self, msg_id: str, caratteri_corpo: int) -> Mail:
        msg = (
            self.s.users()
            .messages()
            .get(userId="me", id=msg_id, format="full")
            .execute()
        )
        payload = msg.get("payload", {})
        intestazioni = {
            h["name"].lower(): h["value"] for h in payload.get("headers", [])
        }

        grezzo_from = intestazioni.get("from", "")
        _, indirizzo = parseaddr(grezzo_from)
        indirizzo = indirizzo.lower()
        dominio = indirizzo.rpartition("@")[2]

        data = ""
        if grezzo_data := intestazioni.get("date"):
            try:
                data = parsedate_to_datetime(grezzo_data).isoformat()
            except (TypeError, ValueError):
                pass

        corpo = _estrai_corpo(payload) or msg.get("snippet", "")

        return Mail(
            msg_id=msg["id"],
            thread_id=msg.get("threadId", ""),
            mittente=indirizzo,
            mittente_completo=grezzo_from,
            dominio=dominio,
            destinatario=intestazioni.get("to", ""),
            oggetto=intestazioni.get("subject", "(nessun oggetto)"),
            data=data,
            corpo=corpo[:caratteri_corpo],
            e_lista=bool(
                intestazioni.get("list-unsubscribe") or intestazioni.get("list-id")
            ),
        )

    # --- etichette ---------------------------------------------------------

    def etichette(self, aggiorna: bool = False) -> dict[str, str]:
        if self._cache_etichette is None or aggiorna:
            risposta = self.s.users().labels().list(userId="me").execute()
            self._cache_etichette = {
                l["name"]: l["id"] for l in risposta.get("labels", [])
            }
        return self._cache_etichette

    def assicura_etichette(self, nomi: list[str]) -> dict[str, str]:
        """Crea le etichette mancanti. Restituisce la mappa nome -> id.

        I nomi annidati ("Banca/LaBanca") si passano interi: Gmail interpreta la
        '/' come gerarchia e materializza da solo l'etichetta genitore.

        Il confronto con le etichette esistenti e' anche senza distinzione fra
        maiuscole e minuscole. Gmail non ammette due etichette che differiscono
        solo per la grafia, quindi crearne una porterebbe a un errore o a un
        doppione: meglio riusare quella che c'e' gia'.
        """
        esistenti = self.etichette(aggiorna=True)
        for nome in nomi:
            if nome in esistenti:
                continue
            # Stessa etichetta con grafia diversa: succede quando le si
            # rinomina dentro Gmail senza aggiornare categories.yaml.
            simile = next(
                (n for n in esistenti if n.lower() == nome.lower()), None
            )
            if simile:
                esistenti[nome] = esistenti[simile]
                print(f"  nota: uso l'etichetta '{simile}' gia' presente in "
                      f"Gmail al posto di '{nome}'")
                continue
            try:
                creata = (
                    self.s.users()
                    .labels()
                    .create(
                        userId="me",
                        body={
                            "name": nome,
                            "labelListVisibility": "labelShow",
                            "messageListVisibility": "show",
                        },
                    )
                    .execute()
                )
                esistenti[creata["name"]] = creata["id"]
            except HttpError as e:
                # 409: creata nel frattempo (o gia' esistente con altra grafia).
                if e.resp.status != 409:
                    raise
                esistenti = self.etichette(aggiorna=True)
        return esistenti

    def applica_etichetta(
        self, msg_id: str, etichetta_id: str | None, rimuovi: list[str] | None = None
    ) -> None:
        """Aggiunge un'etichetta e ne toglie altre, in una sola chiamata.

        `rimuovi` serve quando una mail viene riclassificata: senza, la vecchia
        etichetta resterebbe accanto alla nuova e la casella accumulerebbe
        contraddizioni. Vengono tolte solo etichette che abbiamo messo noi.
        """
        corpo: dict[str, list[str]] = {}
        if etichetta_id:
            corpo["addLabelIds"] = [etichetta_id]
        if rimuovi:
            corpo["removeLabelIds"] = rimuovi
        if not corpo:
            return
        self.s.users().messages().modify(userId="me", id=msg_id, body=corpo).execute()

    # --- filtri ------------------------------------------------------------

    def elenca_filtri(self) -> list[dict]:
        risposta = (
            self.s.users().settings().filters().list(userId="me").execute()
        )
        return risposta.get("filter", [])

    def crea_filtro(self, mittente: str, etichetta_id: str) -> dict:
        """Filtro 'from: <mittente>' che aggiunge un'etichetta.

        `shouldNeverSpam` evita che un mittente riconosciuto e classificato
        finisca nello spam per un falso positivo del filtro antispam.
        """
        return (
            self.s.users().settings().filters().create(
                userId="me",
                body={
                    "criteria": {"from": mittente},
                    "action": {
                        "addLabelIds": [etichetta_id],
                        "removeLabelIds": ["SPAM"],
                    },
                },
            ).execute()
        )

    def elimina_filtro(self, filtro_id: str) -> None:
        self.s.users().settings().filters().delete(
            userId="me", id=filtro_id
        ).execute()

    def indirizzo_utente(self) -> str:
        return self.s.users().getProfile(userId="me").execute().get("emailAddress", "")
