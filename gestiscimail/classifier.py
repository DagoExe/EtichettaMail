"""Classificazione delle mail tramite modello locale servito da Ollama.

Nessun contenuto delle mail lascia il PC: l'unica chiamata di rete e' verso
localhost:11434.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import requests

from .config import ASSE_CONTENUTO, ASSE_MITTENTE, Categoria, Config

PROMPT_SISTEMA = """Sei un classificatore di email. Assegni a ogni email UNA SOLA \
categoria tra quelle elencate.

Regole:
- Scegli sempre una delle categorie elencate, mai una inventata. L'elenco che
  ricevi e' gia' filtrato per questo mittente: le categorie che non compaiono
  sono state escluse a monte, non tentare di recuperarle.
- Giudica di cosa TRATTA la mail. Il fatto che il testo nomini un'azienda o un
  prodotto non basta a farla rientrare in una categoria.
- Leggi per intero la descrizione di una categoria, comprese le esclusioni,
  prima di sceglierla.
- Se nessuna categoria descrive davvero questa mail, scegli quella generica di
  scarto. Non e' un ripiego: e' la risposta corretta per la maggior parte della
  posta, e resta preferibile a una categoria specifica scelta a forza.
- Solo se DUE categorie restano davvero equivalenti, scegli quella che compare
  prima nell'elenco. Non usare l'ordine come scorciatoia negli altri casi.
- "confidenza" e' quanto sei sicuro, da 0.0 a 1.0. Se sei in dubbio metti un
  valore basso: e' preferibile a una categoria sbagliata data con sicurezza.
- "motivazione" e' UNA frase in italiano di massimo 15 parole.

Rispondi esclusivamente con un oggetto JSON, senza testo attorno."""


def _schema(categorie: list[str]) -> dict:
    return {
        "type": "object",
        "properties": {
            "categoria": {"type": "string", "enum": categorie},
            "confidenza": {"type": "number"},
            "motivazione": {"type": "string"},
        },
        "required": ["categoria", "confidenza", "motivazione"],
    }


def costruisci_prompt_categorie(categorie: list[Categoria]) -> str:
    righe = ["CATEGORIE DISPONIBILI (in ordine di priorita'):", ""]
    for i, c in enumerate(categorie, 1):
        righe.append(f"{i}. {c.nome}: {c.descrizione}")
        for e in c.esempi:
            righe.append(f"   esempio di oggetto: {e}")
    return "\n".join(righe)


@dataclass
class Esito:
    categoria: str
    confidenza: float
    motivazione: str
    sotto_soglia: bool = False
    # "dominio" se decisa dal mittente senza interpellare il modello,
    # "modello" altrimenti. Serve a sapere quanto lavoro sta facendo l'AI.
    via: str = "modello"


class Classificatore:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        o = cfg.impostazioni.get("ollama", {})
        self.modello: str = o.get("modello", "mistral:7b-instruct-q4_K_M")
        self.host: str = o.get("host", "http://localhost:11434").rstrip("/")
        self.temperatura: float = float(o.get("temperatura", 0.0))
        self.timeout: int = int(o.get("timeout_secondi", 120))
        self.keep_alive: str = str(o.get("tieni_in_memoria", "10m"))
        self.soglia: float = float(
            cfg.impostazioni.get("classificazione", {}).get("soglia_confidenza", 0.6)
        )
        self.sessione = requests.Session()
        # Il prompt viene composto per ogni insieme di candidate, non una volta
        # sola: mostrare al modello categorie che non puo' scegliere lo
        # confonde e basta. Gli insiemi possibili sono pochi, quindi si cachano.
        self._cache_prompt: dict[tuple[str, ...], str] = {}

    # --- diagnostica -------------------------------------------------------

    def verifica(self) -> tuple[bool, str]:
        """Controlla che Ollama risponda e che il modello sia scaricato."""
        try:
            r = self.sessione.get(f"{self.host}/api/tags", timeout=10)
            r.raise_for_status()
        except requests.RequestException as e:
            return False, (
                f"Ollama non raggiungibile su {self.host} ({e}). "
                "Avvialo con: ollama serve"
            )
        disponibili = [m.get("name", "") for m in r.json().get("models", [])]
        if self.modello not in disponibili:
            return False, (
                f"Il modello '{self.modello}' non risulta scaricato.\n"
                f"  Modelli presenti: {', '.join(disponibili) or 'nessuno'}\n"
                f"  Scaricalo con: ollama pull {self.modello}"
            )
        return True, f"Ollama OK, modello '{self.modello}' disponibile."

    # --- classificazione ---------------------------------------------------

    def _testo_mail(self, mail: dict) -> str:
        indirizzo = mail.get("mittente", "")
        # Il dominio viene estratto qui e mostrato su una riga sua: lasciarlo
        # dedurre dall'indirizzo e' un passaggio in piu' che il modello sbaglia.
        dominio = mail.get("dominio") or indirizzo.rpartition("@")[2]
        return (
            f"Da: {mail.get('mittente_completo') or indirizzo}\n"
            f"DOMINIO DEL MITTENTE: {dominio}\n"
            f"A: {mail.get('destinatario', '')}\n"
            f"Oggetto: {mail.get('oggetto', '')}\n"
            f"Lista di distribuzione: {'si' if mail.get('e_lista') else 'no'}\n"
            f"---\n"
            f"{mail.get('corpo', '')}"
        )

    def _ordina(self, categorie: list[Categoria]) -> list[Categoria]:
        """Mette per prime le categorie che non producono etichette.

        Il modello ha una marcata preferenza posizionale: tende a scegliere le
        prime voci dell'elenco. Misurato su 12 mail di prova, spostare 'Altro'
        dall'ultimo al primo posto ha portato qwen3:4b da 10/12 a 12/12 e
        azzerato le etichette messe dove non servivano.
        E' anche la direzione giusta in cui sbagliare: nel dubbio la mail resta
        com'e', invece di ricevere un'etichetta sbagliata.
        """
        return sorted(categorie, key=lambda c: self.cfg.produce_etichetta(c.nome))

    def classifica(self, mail: dict) -> dict[str, Esito]:
        """Decide su ogni asse. Restituisce {asse: esito}, assi omessi se vuoti.

        I due assi sono indipendenti: il mittente si risolve con un confronto
        di dominio, il contenuto interrogando il modello. Una mail puo' quindi
        ricevere due etichette, per esempio quella della sua banca piu'
        'Banca/Conferma pagamenti'.
        """
        indirizzo = (mail.get("mittente") or "").lower()
        dominio = mail.get("dominio") or indirizzo.rpartition("@")[2]
        esiti: dict[str, Esito] = {}

        mittente = self.cfg.categoria_per_mittente(indirizzo, dominio)
        if mittente is not None:
            preciso = indirizzo in mittente.indirizzi
            esiti[ASSE_MITTENTE] = Esito(
                mittente.nome, 1.0,
                f"mittente riconosciuto: {indirizzo if preciso else dominio}",
                False, via="dominio",
            )

        contenuto = self._contenuto(mail, indirizzo, dominio)
        if contenuto is not None:
            esiti[ASSE_CONTENUTO] = contenuto
        return esiti

    def _contenuto(self, mail: dict, indirizzo: str, dominio: str) -> Esito | None:
        candidate = self._ordina(self.cfg.candidate_contenuto(indirizzo, dominio))
        if not candidate:
            return None

        nomi = tuple(c.nome for c in candidate)
        if nomi not in self._cache_prompt:
            self._cache_prompt[nomi] = costruisci_prompt_categorie(candidate)

        payload = {
            "model": self.modello,
            "messages": [
                {"role": "system", "content": PROMPT_SISTEMA},
                {
                    "role": "user",
                    "content": (
                        f"{self._cache_prompt[nomi]}\n\n"
                        f"EMAIL DA CLASSIFICARE:\n{self._testo_mail(mail)}"
                    ),
                },
            ],
            "stream": False,
            "format": _schema(list(nomi)),
            # 200 token bastano largamente per l'oggetto JSON richiesto e
            # mettono un tetto al danno se il modello parte per la tangente.
            "options": {"temperature": self.temperatura, "num_predict": 200},
            # Il modello resta in VRAM fra una mail e l'altra: ricaricarlo a
            # ogni chiamata costerebbe piu' della classificazione stessa.
            "keep_alive": self.keep_alive,
            # Determinante sui modelli ibridi tipo qwen3: senza questo il
            # modello "ragiona" per un minuto prima di rispondere, per un
            # compito che non lo richiede. Sui modelli non pensanti e' ignorato.
            "think": False,
        }

        try:
            r = self.sessione.post(
                f"{self.host}/api/chat", json=payload, timeout=self.timeout
            )
            r.raise_for_status()
            contenuto = r.json()["message"]["content"]
        except requests.RequestException as e:
            return Esito(self.cfg.fallback, 0.0, f"errore di rete verso Ollama: {e}", True)
        except (KeyError, ValueError) as e:
            return Esito(self.cfg.fallback, 0.0, f"risposta di Ollama illeggibile: {e}", True)

        try:
            dati = json.loads(contenuto)
        except json.JSONDecodeError:
            return Esito(self.cfg.fallback, 0.0, "il modello non ha prodotto JSON valido", True)

        categoria = str(dati.get("categoria", "")).strip()
        motivazione = " ".join(str(dati.get("motivazione", "")).split())[:300]
        try:
            confidenza = max(0.0, min(1.0, float(dati.get("confidenza", 0.0))))
        except (TypeError, ValueError):
            confidenza = 0.0

        # Lo schema JSON dovrebbe garantirlo, ma un modello quantizzato puo'
        # sempre sorprendere: non fidarsi e' gratis.
        if categoria not in nomi:
            return Esito(
                self.cfg.fallback, confidenza,
                f"categoria non prevista dal modello: '{categoria}'", True,
            )

        if confidenza < self.soglia:
            return Esito(
                self.cfg.fallback, confidenza,
                f"{motivazione} [proposta: {categoria}, confidenza sotto {self.soglia:.2f}]",
                True,
            )

        return Esito(categoria, confidenza, motivazione, False)
