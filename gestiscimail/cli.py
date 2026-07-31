"""Interfaccia a riga di comando di GestisciMail.

Flusso previsto:
    auth              una volta sola, autorizza l'accesso a Gmail
    classifica        il modello locale legge e decide (non tocca Gmail)
    applica           scrive le etichette in Gmail
    regole            mostra le regole deducibili dalle classificazioni
    esporta-filtri    genera il file da importare in Gmail
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import filters_export, rules
from .classifier import Classificatore
from .config import (ASSE_CONTENUTO, ASSE_MITTENTE, ASSI, CARTELLA_DATI, carica,
                     istante_configurazione)
from .gmail import ClientGmail, ErroreAuth, autentica
from .store import Assegnazione, Messaggio, Store


def _titolo(testo: str) -> None:
    print(f"\n{testo}\n{'-' * len(testo)}")


def _tronca(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _apri(cfg) -> Store:
    """Apre l'archivio, migrandolo al volo se e' del vecchio formato.

    L'archivio a etichetta singola diventa a due assi assegnando ogni vecchia
    categoria all'asse a cui appartiene oggi. Lo stato di applicazione viene
    conservato, quindi le mail gia' etichettate in Gmail non vengono ritoccate.
    """
    store = Store()
    migrate = store.migra_se_serve(cfg.asse_di)
    if migrate:
        print(f"Archivio convertito al formato a due assi: {migrate} classificazioni.")
        print("Una copia del vecchio formato resta nella tabella "
              "'classificazioni_vecchia'.\n")
    return store


# --- comandi ---------------------------------------------------------------


def cmd_auth(args) -> int:
    try:
        servizio = autentica(rinnova=getattr(args, "rinnova", False))
    except ErroreAuth as e:
        print(f"ERRORE: {e}", file=sys.stderr)
        return 1
    client = ClientGmail(servizio)
    print(f"Autenticato come: {client.indirizzo_utente()}")
    print(f"Token salvato in: {(CARTELLA_DATI / 'token.json')}")
    return 0


def cmd_verifica(args) -> int:
    cfg = carica()
    ok, messaggio = Classificatore(cfg).verifica()
    print(messaggio)
    print(f"\nCategorie configurate ({len(cfg.categorie)}), in ordine di priorita':")
    for c in cfg.categorie:
        if cfg.produce_etichetta(c.nome):
            print(f"  - {cfg.etichetta_gmail(c.nome)}")
        else:
            print(f"  - {c.nome:<24} (nessuna etichetta: la mail resta com'e')")
    print(f"  - {cfg.etichetta_gmail(cfg.fallback):<24} (ripiego, da rivedere a mano)")
    return 0 if ok else 1


def cmd_classifica(args) -> int:
    cfg = carica()
    classificatore = Classificatore(cfg)
    ok, messaggio = classificatore.verifica()
    if not ok:
        print(f"ERRORE: {messaggio}", file=sys.stderr)
        return 1

    g = cfg.impostazioni.get("gmail", {})
    query = args.query or g.get("query", "in:inbox")
    massimo = args.max or int(g.get("max_messaggi", 200))
    caratteri = int(g.get("caratteri_corpo", 1500))
    salta = bool(
        cfg.impostazioni.get("classificazione", {}).get("salta_gia_classificate", True)
    )

    try:
        client = ClientGmail(autentica())
    except ErroreAuth as e:
        print(f"ERRORE: {e}", file=sys.stderr)
        return 1

    _titolo(f"Ricerca messaggi: {query}")
    ids = client.elenca_id(query, massimo)
    print(f"Trovati {len(ids)} messaggi (limite {massimo}).")

    with _apri(cfg) as store:
        if args.solo_dominio:
            voluti = store.msg_id_per_dominio(args.solo_dominio)
            prima = len(ids)
            ids = [i for i in ids if i in voluti]
            print(f"Filtro sui mittenti che contengono "
                  f"{', '.join(args.solo_dominio)}: {len(ids)} messaggi su {prima}.")
        elif args.solo_categoria:
            ignote = set(args.solo_categoria) - set(
                cfg.nomi_categorie + [cfg.fallback]
            )
            if ignote:
                print(f"ERRORE: categorie inesistenti: {', '.join(sorted(ignote))}",
                      file=sys.stderr)
                return 1
            voluti = store.msg_id_per_categoria(args.solo_categoria)
            prima = len(ids)
            ids = [i for i in ids if i in voluti]
            print(f"Filtro su {', '.join(args.solo_categoria)}: "
                  f"{len(ids)} messaggi su {prima}.")
        elif salta and not args.riclassifica:
            noti = store.gia_classificati()
            prima = len(ids)
            ids = [i for i in ids if i not in noti]
            if prima != len(ids):
                print(f"Gia' classificati in precedenza: {prima - len(ids)}, saltati.")

        if not ids:
            print("Niente di nuovo da classificare.")
            return 0

        _titolo(f"Classificazione con {classificatore.modello}")
        inizio = time.monotonic()
        incerte = da_dominio = doppie = 0

        for n, msg_id in enumerate(ids, 1):
            try:
                mail = client.leggi(msg_id, caratteri)
            except Exception as e:  # una mail malformata non ferma il lotto
                print(f"[{n}/{len(ids)}] lettura fallita ({msg_id}): {e}")
                continue

            esiti = classificatore.classifica(mail.come_dizionario())
            incerte += sum(e.sotto_soglia for e in esiti.values())
            da_dominio += ASSE_MITTENTE in esiti
            doppie += len([
                a for a, e in esiti.items() if cfg.produce_etichetta(e.categoria)
            ]) > 1

            store.salva(
                Messaggio(
                    msg_id=mail.msg_id,
                    thread_id=mail.thread_id,
                    mittente=mail.mittente,
                    dominio=mail.dominio,
                    oggetto=mail.oggetto,
                    data_mail=mail.data,
                    modello=classificatore.modello,
                    destinatario=mail.destinatario,
                    e_lista=mail.e_lista,
                    corpo=mail.corpo,
                ),
                [
                    Assegnazione(asse, e.categoria, e.confidenza, e.motivazione)
                    for asse, e in esiti.items()
                ],
            )

            mostrate = " + ".join(
                cfg.etichetta_gmail(esiti[a].categoria)
                for a in ASSI if a in esiti
                and cfg.produce_etichetta(esiti[a].categoria)
            ) or "(nessuna etichetta)"
            print(
                f"[{n}/{len(ids)}] {_tronca(mostrate, 46):<46} "
                f"{_tronca(mail.mittente, 28):<28} {_tronca(mail.oggetto, 34)}"
            )

        durata = time.monotonic() - inizio
        _titolo("Riepilogo")
        print(f"Classificate {len(ids)} mail in {durata:.0f}s "
              f"({durata / max(1, len(ids)):.1f}s per mail).")
        print(f"Con un mittente riconosciuto: {da_dominio} "
              f"({da_dominio / max(1, len(ids)):.0%}).")
        print(f"Con due etichette (mittente + contenuto): {doppie} "
              f"({doppie / max(1, len(ids)):.0%}).")
        if incerte:
            print(f"Incerte, finite in '{cfg.fallback}': {incerte}.")
        asse_corrente = None
        for asse, categoria, quante in store.conteggio_categorie():
            if asse != asse_corrente:
                print(f"\n  asse {asse}:")
                asse_corrente = asse
            print(f"    {categoria:<24} {quante:>6}")

        _msg, tot, applicate, senza = store.totali()
        print(f"\nEtichette in attesa di essere scritte in Gmail: "
              f"{tot - applicate - senza}")
        print("Nessuna etichetta e' stata applicata (questo comando e' di sola lettura).")
        print("Rivedi con:  python -m gestiscimail anteprima")
        print("Applica con: python -m gestiscimail applica --conferma")
    return 0


def cmd_anteprima(args) -> int:
    cfg = carica()
    with _apri(cfg) as store:
        gruppi = store.per_messaggio(
            limite=args.limite, categoria=args.categoria,
            solo_pendenti=args.solo_pendenti,
        )
        if not gruppi:
            print("Niente da mostrare. Lancia prima 'classifica'.")
            return 0

        _titolo(f"Anteprima ({len(gruppi)} mail)")
        for g in gruppi:
            m = g["messaggio"]
            per_asse = {a["asse"]: a for a in g["assegnazioni"]}
            etichette = [
                per_asse[x] for x in ASSI
                if x in per_asse and cfg.produce_etichetta(per_asse[x]["categoria"])
            ]
            testo = " + ".join(cfg.etichetta_gmail(a["categoria"]) for a in etichette)
            print(f"\n  {testo or '(nessuna etichetta)'}")
            print(f"  da:      {_tronca(m['mittente'], 70)}")
            print(f"  oggetto: {_tronca(m['oggetto'], 70)}")
            for x in ASSI:
                if x not in per_asse:
                    continue
                a = per_asse[x]
                print(f"  {a['asse']:<9} {a['categoria']:<22} "
                      f"[{a['confidenza']:.2f}] {_tronca(a['motivazione'], 60)}")
    return 0


def cmd_applica(args) -> int:
    cfg = carica()
    with _apri(cfg) as store:
        tutte_pendenti = store.da_applicare()
        if not tutte_pendenti:
            print("Nessuna etichetta da applicare.")
            return 0

        # Le categorie senza etichetta ('Altro') non vanno scritte in Gmail:
        # restano solo come decisione registrata nel database locale.
        pendenti = [r for r in tutte_pendenti if cfg.produce_etichetta(r["categoria"])]
        ignorate = len(tutte_pendenti) - len(pendenti)

        # Assegnazioni riclassificate che in Gmail portano ancora l'etichetta
        # vecchia. Una riga torna "da applicare" solo se la categoria di
        # QUELL'ASSE e' cambiata (lo garantisce Store.salva), quindi un
        # `etichetta_id` ancora presente e' l'etichetta di prima, da togliere.
        # La chiave comprende l'asse: correggere il contenuto non deve
        # scalfire l'etichetta del mittente, e viceversa.
        da_ripulire = {
            (r["msg_id"], r["asse"]): r["etichetta_id"]
            for r in tutte_pendenti if r["etichetta_id"]
        }

        conteggi: dict[str, int] = {}
        for r in pendenti:
            conteggi[r["categoria"]] = conteggi.get(r["categoria"], 0) + 1

        _titolo(f"Etichette da scrivere in Gmail: {len(pendenti)}")
        for categoria, quante in sorted(conteggi.items(), key=lambda x: -x[1]):
            print(f"  {cfg.etichetta_gmail(categoria):<28} {quante:>5}")
        if ignorate:
            print(f"\n{ignorate} decisioni sono "
                  f"'{', '.join(sorted(cfg.senza_etichetta))}': nessuna etichetta.")
        if da_ripulire:
            print(f"{len(da_ripulire)} etichette vecchie verranno tolte "
                  "(mail riclassificate).")
        if not pendenti and not da_ripulire:
            print("\nNiente da modificare in Gmail.")
            return 0

        if not args.conferma:
            print("\nEsecuzione di prova: non e' stato modificato nulla.")
            print("Per applicare davvero, rilancia con --conferma")
            return 0

        try:
            client = ClientGmail(autentica())
        except ErroreAuth as e:
            print(f"ERRORE: {e}", file=sys.stderr)
            return 1

        necessarie = sorted({cfg.etichetta_gmail(r["categoria"]) for r in pendenti})
        etichette = client.assicura_etichette(necessarie)
        print(f"\nEtichette pronte in Gmail: {len(necessarie)}")

        fatte = falliti = tolte = 0
        for n, r in enumerate(tutte_pendenti, 1):
            msg_id, asse = r["msg_id"], r["asse"]
            vecchia = da_ripulire.get((msg_id, asse))
            etichetta_id = None

            if cfg.produce_etichetta(r["categoria"]):
                nome = cfg.etichetta_gmail(r["categoria"])
                etichetta_id = etichette.get(nome)
                if not etichetta_id:
                    print(f"[{n}] etichetta '{nome}' non trovata, salto")
                    falliti += 1
                    continue
                if etichetta_id == vecchia:
                    vecchia = None  # gia' giusta, niente da togliere

            try:
                client.applica_etichetta(
                    msg_id, etichetta_id, [vecchia] if vecchia else None
                )
                if etichetta_id:
                    store.segna_applicata(msg_id, asse, etichetta_id)
                    fatte += 1
                else:
                    store.segna_senza_etichetta([(msg_id, asse)])
                tolte += bool(vecchia)
            except Exception as e:
                print(f"[{n}] errore su {msg_id} ({asse}): {e}")
                falliti += 1
            if n % 50 == 0:
                print(f"  ...{n}/{len(tutte_pendenti)}")

        _titolo("Fatto")
        print(f"Etichette applicate: {fatte}")
        if tolte:
            print(f"Etichette vecchie rimosse: {tolte}")
        if ignorate:
            print(f"Lasciate senza etichetta di proposito: {ignorate}")
        if falliti:
            print(f"Non riuscite: {falliti}")
        print("Sono reversibili: in Gmail cerca 'label:AI' e rimuovile in blocco.")
    return 0


def _durata(secondi: float) -> str:
    if secondi < 90:
        return f"{secondi:.0f}s"
    if secondi < 5400:
        return f"{secondi / 60:.0f} min"
    return f"{secondi / 3600:.1f} ore"


def cmd_addestra(args) -> int:
    """Passa in rassegna tutto l'archivio e completa le decisioni mancanti.

    E' interrompibile: ogni mail viene salvata appena decisa, e rilanciando il
    comando riprende da dove era rimasto invece di ricominciare.

    Usa il testo salvato in locale quando c'e', quindi la seconda passata (per
    esempio dopo aver ritoccato le descrizioni) non ripassa da Gmail.
    """
    cfg = carica()
    classificatore = Classificatore(cfg)
    ok, messaggio = classificatore.verifica()
    if not ok:
        print(f"ERRORE: {messaggio}", file=sys.stderr)
        return 1

    caratteri = int(cfg.impostazioni.get("gmail", {}).get("caratteri_corpo", 1500))

    with _apri(cfg) as store:
        totali_archivio, in_cache = store.stato_cache()
        if not totali_archivio:
            print("Archivio vuoto. Lancia prima 'classifica' per popolarlo.")
            return 0

        momento = istante_configurazione()
        righe = store.da_addestrare(
            tutto=args.tutto, dal_momento=momento, forza=args.forza)
        if args.max:
            righe = righe[: args.max]

        _titolo("Training sull'archivio")
        print(f"Mail in archivio:          {totali_archivio}")
        print(f"Con il testo gia' salvato: {in_cache} "
              f"({in_cache / totali_archivio:.0%})")
        if args.forza:
            modo = "  (proprio tutte, --forza)"
        elif args.tutto:
            modo = "  (incomplete, piu' quelle decise prima dell'ultima "                   "modifica alla configurazione)"
        else:
            modo = "  (solo quelle senza decisione sul contenuto)"
        print(f"Da elaborare adesso:       {len(righe)}{modo}")
        if args.tutto and momento:
            print(f"Configurazione modificata: {momento[:16].replace('T', ' ')} UTC")
        if not righe:
            print("\nNiente da fare: ogni mail ha gia' una decisione su entrambi gli assi.")
            return 0

        da_scaricare = sum(1 for r in righe if not r["corpo"])
        if da_scaricare:
            print(f"Da riscaricare da Gmail:   {da_scaricare} "
                  "(il testo non era ancora salvato)")
        stima = len(righe) * (1.0 if da_scaricare else 0.8)
        print(f"\nTempo stimato: circa {_durata(stima)}. "
              "Si puo' interrompere con Ctrl+C: il lavoro fatto resta.")

        client = None
        if da_scaricare:
            try:
                client = ClientGmail(autentica())
            except ErroreAuth as e:
                print(f"ERRORE: {e}", file=sys.stderr)
                return 1

        print()
        inizio = time.monotonic()
        fatte = saltate = doppie = 0
        for n, r in enumerate(righe, 1):
            m = Messaggio(
                msg_id=r["msg_id"], thread_id=r["thread_id"], mittente=r["mittente"],
                dominio=r["dominio"], oggetto=r["oggetto"], data_mail=r["data_mail"],
                modello=classificatore.modello, destinatario=r["destinatario"] or "",
                e_lista=bool(r["e_lista"]), corpo=r["corpo"] or "",
            )
            if not m.corpo and client is not None:
                try:
                    fresca = client.leggi(r["msg_id"], caratteri)
                    m.corpo = fresca.corpo
                    m.destinatario = fresca.destinatario
                    m.e_lista = fresca.e_lista
                except Exception as e:
                    print(f"[{n}/{len(righe)}] lettura fallita ({r['msg_id']}): {e}")
                    saltate += 1
                    continue

            esiti = classificatore.classifica(m.come_dizionario())
            store.salva(m, [
                Assegnazione(asse, e.categoria, e.confidenza, e.motivazione)
                for asse, e in esiti.items()
            ])
            fatte += 1
            doppie += len([
                a for a, e in esiti.items() if cfg.produce_etichetta(e.categoria)
            ]) > 1

            if n % 25 == 0 or n == len(righe):
                trascorso = time.monotonic() - inizio
                rimanenti = (trascorso / n) * (len(righe) - n)
                print(f"  {n}/{len(righe)}  ({n / len(righe):.0%})  "
                      f"trascorso {_durata(trascorso)}, "
                      f"mancano circa {_durata(rimanenti)}")

        durata = time.monotonic() - inizio
        _titolo("Training completato")
        print(f"Mail elaborate: {fatte} in {_durata(durata)} "
              f"({durata / max(1, fatte):.2f}s ciascuna)")
        if saltate:
            print(f"Saltate per errore di lettura: {saltate}")
        print(f"Con due etichette: {doppie} ({doppie / max(1, fatte):.0%})")

        asse_corrente = None
        for asse, categoria, quante in store.conteggio_categorie():
            if asse != asse_corrente:
                print(f"\nAsse {asse}:")
                asse_corrente = asse
            print(f"  {categoria:<24} {quante:>6}")

        righe_tutte = store.tutte()
    trovate = rules.da_configurazione(cfg, righe_tutte) + rules.estrai(righe_tutte, cfg)
    coperte, totali = rules.copertura(trovate, righe_tutte)
    _titolo("Effetto sulle regole")
    print(f"Regole ricavabili: {len(trovate)} (coprono il {coperte / totali:.0%} "
          "delle mail)")
    print("\nProssimi passi:")
    print("  python -m gestiscimail applica --conferma       scrive le etichette")
    print("  python -m gestiscimail sincronizza-filtri       aggiorna i filtri Gmail")
    return 0


def cmd_riallinea(args) -> int:
    """Ricalcola l'asse del mittente su tutto l'archivio, senza rete ne' modello.

    Il mittente si decide confrontando il dominio, quindi non serve rileggere
    le mail da Gmail ne' interpellare il modello: basta riapplicare i domini di
    `categories.yaml` a cio' che e' gia' in archivio. E' il modo rapido di
    propagare l'aggiunta di un dominio nuovo a migliaia di mail.

    Aggiunge o corregge le assegnazioni; non ne toglie. Se hai RIMOSSO un
    dominio dalla configurazione, quell'etichetta va tolta a mano da Gmail.
    """
    cfg = carica()
    with _apri(cfg) as store:
        righe = [r for r in store.tutte() if r["asse"] == ASSE_MITTENTE]
        gia = {r["msg_id"]: r["categoria"] for r in righe}
        tutti = store.per_messaggio(limite=10**9)
        if not tutti:
            print("Archivio vuoto. Lancia prima 'classifica'.")
            return 0

        nuove: dict[str, int] = {}
        cambiate = 0
        for g in tutti:
            m = g["messaggio"]
            cat = cfg.categoria_per_mittente(m["mittente"] or "", m["dominio"] or "")
            if cat is None:
                continue
            precedente = gia.get(m["msg_id"])
            if precedente == cat.nome:
                continue
            if precedente is None:
                nuove[cat.nome] = nuove.get(cat.nome, 0) + 1
            else:
                cambiate += 1
            if args.conferma:
                store.assegna(m["msg_id"], Assegnazione(
                    ASSE_MITTENTE, cat.nome, 1.0,
                    f"mittente riconosciuto: {m['dominio']}"))
        if args.conferma:
            store.commit()

        _titolo("Riallineamento dell'asse mittente")
        if not nuove and not cambiate:
            print("Tutto gia' allineato: nessun mittente nuovo da riconoscere.")
            return 0
        for categoria, quante in sorted(nuove.items(), key=lambda x: -x[1]):
            print(f"  {cfg.etichetta_gmail(categoria):<28} +{quante}")
        if cambiate:
            print(f"  {cambiate} assegnazioni cambiate di categoria")
        if not args.conferma:
            print("\nEsecuzione di prova: l'archivio non e' stato modificato.")
            print("Per applicare, rilancia con --conferma")
        else:
            print("\nArchivio aggiornato. Scrivi le etichette con:")
            print("  python -m gestiscimail applica --conferma")
    return 0


def cmd_dimentica(args) -> int:
    """Azzera l'archivio locale per ricominciare da capo.

    Non tocca Gmail: le etichette gia' applicate restano dove sono. Cancellato
    l'archivio, pero', il programma non sa piu' di averle messe e non potra'
    toglierle da solo: per una pulizia completa parti da 'applica' dopo una
    riclassificazione, oppure rimuovile a mano cercando 'label:AI' in Gmail.
    """
    with _apri(cfg) as store:
        _msg, tot, applicate, _ = store.totali()
        if not tot:
            print("L'archivio locale e' gia' vuoto.")
            return 0
        _titolo("Attenzione")
        print(f"Sto per cancellare {tot} classificazioni dall'archivio locale.")
        if applicate:
            print(f"{applicate} di queste hanno un'etichetta in Gmail, che "
                  "RESTERA' li'\ne non sara' piu' rimovibile automaticamente.")
        if not args.conferma:
            print("\nEsecuzione di prova: non e' stato cancellato nulla.")
            print("Per cancellare davvero, rilancia con --conferma")
            return 0
        print(f"\nCancellate {store.svuota()} classificazioni.")
    return 0


def cmd_regole(args) -> int:
    cfg = carica()
    with _apri(cfg) as store:
        righe = store.tutte()

    certe = rules.da_configurazione(cfg, righe)
    _titolo(f"Regole certe, dai domini in categories.yaml: {len(certe)}")
    print("Valgono da subito: quelle categorie sono decise dal solo mittente.\n")
    for r in certe:
        print(f"  {r}")

    if not righe:
        print("\nNessuna mail ancora classificata: lancia 'classifica' per")
        print("scoprire anche le regole sui mittenti non previsti.")
        return 0

    scoperte = rules.estrai(righe, cfg)
    par = cfg.impostazioni.get("regole", {})
    _titolo(f"Regole scoperte dal modello: {len(scoperte)}")
    print(f"(almeno {par.get('supporto_minimo', 3)} mail dallo stesso mittente, "
          f"con almeno il {float(par.get('purezza_minima', 0.85)):.0%} "
          f"nella stessa categoria)\n")

    if scoperte:
        for r in scoperte:
            print(f"  {r}")
    else:
        print("  Nessun mittente nuovo e' ancora abbastanza frequente e coerente.")
        print("  Classifica piu' mail, oppure abbassa 'supporto_minimo'.")

    coperte, totali = rules.copertura(certe + scoperte, righe)
    _titolo("Effetto stimato")
    print(f"Insieme coprono {coperte} delle {totali} mail classificate "
          f"({coperte / totali:.0%}).")
    print("Tradotto: circa questa quota di posta futura verrebbe etichettata")
    print("da Gmail senza bisogno del PC acceso.")
    return 0


def cmd_esporta_filtri(args) -> int:
    cfg = carica()
    with _apri(cfg) as store:
        righe = store.tutte()

    certe = rules.da_configurazione(cfg, righe)
    scoperte = rules.estrai(righe, cfg) if righe else []
    trovate = certe + scoperte
    if not trovate:
        print("Nessuna regola da esportare. Vedi 'regole'.")
        return 0

    destinazione = Path(args.output) if args.output else (CARTELLA_DATI / "filtri_gmail.xml")
    percorso = filters_export.scrivi(trovate, cfg, destinazione)

    _titolo(f"Scritti {len(trovate)} filtri")
    print(f"  {len(certe)} dai domini dichiarati in categories.yaml")
    print(f"  {len(scoperte)} scoperti dal modello sulla tua posta")
    print(f"\nFile: {percorso}\n")
    print("Per attivarli (gratis, lato Google):")
    print("  1. Gmail -> ingranaggio -> Visualizza tutte le impostazioni")
    print("  2. scheda 'Filtri e indirizzi bloccati'")
    print("  3. 'Importa filtri' -> scegli questo file -> 'Apri file'")
    print("  4. rivedi l'elenco, poi 'Crea filtri'")
    print("\nSpunta 'Applica i nuovi filtri alle conversazioni esistenti'")
    print("solo se vuoi etichettare anche lo storico.")
    print("\nLe etichette devono esistere prima: lanciale con 'applica --conferma',")
    print("oppure creale a mano in Gmail.")
    return 0


def cmd_sincronizza_filtri(args) -> int:
    """Allinea i filtri di Gmail alle regole attuali, senza passare dall'XML.

    Reimportare il file XML creerebbe doppioni di cio' che gia' c'e'; qui si
    confronta filtro per filtro e si tocca solo la differenza.

    Un filtro e' considerato "nostro" se aggiunge una delle etichette gestite
    da questa configurazione e seleziona per mittente. Quelli scritti a mano
    che fanno altro non vengono mai toccati.
    """
    cfg = carica()
    with _apri(cfg) as store:
        righe = store.tutte()
    regole = rules.da_configurazione(cfg, righe) + (
        rules.estrai(righe, cfg) if righe else []
    )
    if not regole:
        print("Nessuna regola da sincronizzare. Vedi 'regole'.")
        return 0

    try:
        client = ClientGmail(autentica())
    except ErroreAuth as e:
        print(f"ERRORE: {e}", file=sys.stderr)
        return 1

    etichette = client.etichette(aggiorna=True)
    per_id = {v: k for k, v in etichette.items()}
    nostre = set(cfg.tutte_etichette_gmail)

    try:
        esistenti = client.elenca_filtri()
    except Exception as e:
        print(f"ERRORE nel leggere i filtri: {e}", file=sys.stderr)
        print("\nSe l'errore parla di permessi, il token e' stato creato prima")
        print("che servisse gestire i filtri. Rigeneralo con:")
        print("  python -m gestiscimail auth --rinnova")
        return 1

    # Cio' che c'e' gia', nella stessa forma delle regole: (mittente, etichetta)
    attuali: dict[tuple[str, str], str] = {}
    altrui = 0
    for f in esistenti:
        criteri = f.get("criteria", {})
        aggiunte = f.get("action", {}).get("addLabelIds", [])
        nomi = [per_id.get(i, "") for i in aggiunte]
        gestite = [n for n in nomi if n in nostre]
        if not gestite or not criteri.get("from"):
            altrui += 1
            continue
        # Un filtro con criteri in piu' non e' uno dei nostri: non rimuoverlo.
        if set(criteri) - {"from"}:
            altrui += 1
            continue
        attuali[(criteri["from"].strip().lower(), gestite[0])] = f["id"]

    volute = {
        (r.criterio_gmail.lower(), cfg.etichetta_gmail(r.categoria)): r
        for r in regole if cfg.produce_etichetta(r.categoria)
    }

    da_creare = [r for k, r in volute.items() if k not in attuali]
    obsoleti = {k: i for k, i in attuali.items() if k not in volute}
    invariati = len(attuali) - len(obsoleti)

    _titolo("Confronto con i filtri presenti in Gmail")
    print(f"Filtri gestiti da GestisciMail: {len(attuali)}")
    print(f"  invariati:  {invariati}")
    print(f"  da creare:  {len(da_creare)}")
    print(f"  obsoleti:   {len(obsoleti)}")
    if altrui:
        print(f"Filtri tuoi, non toccati in nessun caso: {altrui}")

    if da_creare:
        print("\nDa creare:")
        for r in da_creare[:20]:
            print(f"  + {r.criterio_gmail:<38} -> {cfg.etichetta_gmail(r.categoria)}")
        if len(da_creare) > 20:
            print(f"  ... e altri {len(da_creare) - 20}")
    if obsoleti:
        print("\nObsoleti (non corrispondono piu' a nessuna regola):")
        for (mitt, etich) in list(obsoleti)[:20]:
            print(f"  - {mitt:<38} -> {etich}")
        if len(obsoleti) > 20:
            print(f"  ... e altri {len(obsoleti) - 20}")
        if not args.rimuovi_obsoleti:
            print("\n  Restano dove sono. Per toglierli aggiungi --rimuovi-obsoleti")

    if not da_creare and not (obsoleti and args.rimuovi_obsoleti):
        print("\nNiente da modificare.")
        return 0

    if not args.conferma:
        print("\nEsecuzione di prova: in Gmail non e' stato modificato nulla.")
        print("Per applicare davvero, rilancia con --conferma")
        return 0

    creati = falliti = rimossi = 0
    for r in da_creare:
        nome = cfg.etichetta_gmail(r.categoria)
        etichetta_id = etichette.get(nome)
        if not etichetta_id:
            etichetta_id = client.assicura_etichette([nome]).get(nome)
        try:
            client.crea_filtro(r.criterio_gmail, etichetta_id)
            creati += 1
        except Exception as e:
            print(f"  errore creando {r.criterio_gmail}: {e}")
            falliti += 1

    if args.rimuovi_obsoleti:
        for chiave, filtro_id in obsoleti.items():
            try:
                client.elimina_filtro(filtro_id)
                rimossi += 1
            except Exception as e:
                print(f"  errore rimuovendo {chiave[0]}: {e}")
                falliti += 1

    _titolo("Fatto")
    print(f"Filtri creati: {creati}")
    if rimossi:
        print(f"Filtri rimossi: {rimossi}")
    if falliti:
        print(f"Non riusciti: {falliti}")
    print("\nI filtri agiscono sulla posta IN ARRIVO. Per lo storico usa")
    print("'classifica' e 'applica', che lavorano anche sulle mail gia' ricevute.")
    return 0


def cmd_stato(args) -> int:
    cfg = carica()
    with _apri(cfg) as store:
        messaggi, tot, applicate, senza = store.totali()
        _titolo("Stato")
        print(f"Mail classificate:        {messaggi}")
        print(f"Decisioni prese:          {tot}  (fino a una per asse)")
        print(f"Etichette gia' in Gmail:  {applicate}")
        print(f"Senza etichetta (voluto): {senza}")
        print(f"In attesa:                {tot - applicate - senza}")
        if messaggi:
            asse_corrente = None
            for asse, categoria, quante in store.conteggio_categorie():
                if asse != asse_corrente:
                    print(f"\nAsse {asse}:")
                    asse_corrente = asse
                barra = "#" * round(28 * quante / messaggi)
                print(f"  {categoria:<24} {quante:>6}  {barra}")
        righe = store.tutte()
    if righe:
        trovate = rules.da_configurazione(cfg, righe) + rules.estrai(righe, cfg)
        coperte, totali = rules.copertura(trovate, righe)
        print(f"\nRegole automatizzabili: {len(trovate)} "
              f"(coprono il {coperte / totali:.0%} delle decisioni)")
    print(f"\nDatabase: {CARTELLA_DATI / 'gestiscimail.db'}")
    return 0


# --- parser ----------------------------------------------------------------


def costruisci_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m gestiscimail",
        description="Etichettatura automatica di Gmail con modello AI locale.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
ordine consigliato:
  auth                          autorizza l'accesso a Gmail (una volta sola)
  verifica                      controlla Ollama e la configurazione
  classifica                    scarica e classifica mail nuove
  addestra                      ripassa l'archivio completando le decisioni
  riallinea --conferma          ricalcola i mittenti dai domini, senza modello
  anteprima                     rivedi le decisioni
  applica --conferma            scrive le etichette in Gmail
  regole                        cosa si puo' automatizzare lato Google
  sincronizza-filtri            aggiorna i filtri direttamente in Gmail
  esporta-filtri                in alternativa, genera l'XML da importare
""",
    )
    sub = p.add_subparsers(dest="comando", required=True)

    au = sub.add_parser("auth", help="autorizza l'accesso a Gmail")
    au.add_argument("--rinnova", action="store_true",
                    help="butta l'autorizzazione salvata e rifalla da capo")
    au.set_defaults(f=cmd_auth)

    ad = sub.add_parser("addestra",
                        help="ripassa tutto l'archivio completando le decisioni")
    ad.add_argument("--tutto", action="store_true",
                    help="rifa' anche le decisioni prese prima dell'ultima "
                         "modifica alla configurazione. Riprendibile: cio' che "
                         "e' gia' aggiornato viene saltato")
    ad.add_argument("--forza", action="store_true",
                    help="rielabora davvero tutto, anche cio' che e' gia' "
                         "aggiornato")
    ad.add_argument("--max", type=int, help="fermati dopo N mail")
    ad.set_defaults(f=cmd_addestra)

    sf = sub.add_parser("sincronizza-filtri",
                        help="allinea i filtri di Gmail alle regole attuali")
    sf.add_argument("--conferma", action="store_true",
                    help="senza questo flag e' una prova a vuoto")
    sf.add_argument("--rimuovi-obsoleti", action="store_true",
                    dest="rimuovi_obsoleti",
                    help="elimina anche i filtri che non corrispondono piu' a "
                         "nessuna regola")
    sf.set_defaults(f=cmd_sincronizza_filtri)
    sub.add_parser("verifica", help="controlla Ollama e la configurazione").set_defaults(
        f=cmd_verifica
    )

    c = sub.add_parser("classifica", help="classifica le mail (sola lettura)")
    c.add_argument("--query", help="query Gmail, sovrascrive settings.yaml")
    c.add_argument("--max", type=int, help="numero massimo di mail")
    c.add_argument("--riclassifica", action="store_true",
                   help="rianalizza anche le mail gia' in archivio")
    c.add_argument("--solo-categoria", nargs="+", dest="solo_categoria",
                   metavar="CAT",
                   help="rianalizza solo le mail finite in queste categorie, "
                        "es. --solo-categoria Altro Incerto")
    c.add_argument("--solo-dominio", nargs="+", dest="solo_dominio",
                   metavar="FRAMMENTO",
                   help="rianalizza solo le mail di questi mittenti, per "
                        "frammento di indirizzo, es. --solo-dominio flixbus ryanair")
    c.set_defaults(f=cmd_classifica)

    a = sub.add_parser("anteprima", help="mostra le decisioni del modello")
    a.add_argument("--limite", type=int, default=30)
    a.add_argument("--categoria", help="filtra per categoria")
    a.add_argument("--solo-pendenti", action="store_true", dest="solo_pendenti",
                   help="solo quelle non ancora applicate a Gmail")
    a.set_defaults(f=cmd_anteprima)

    ap = sub.add_parser("applica", help="scrive le etichette in Gmail")
    ap.add_argument("--conferma", action="store_true",
                    help="senza questo flag e' una prova a vuoto")
    ap.set_defaults(f=cmd_applica)

    sub.add_parser("regole", help="regole deducibili dalle classificazioni").set_defaults(
        f=cmd_regole
    )

    e = sub.add_parser("esporta-filtri", help="genera i filtri per Gmail")
    e.add_argument("--output", help="percorso del file XML")
    e.set_defaults(f=cmd_esporta_filtri)

    sub.add_parser("stato", help="riepilogo dell'archivio locale").set_defaults(f=cmd_stato)

    ra = sub.add_parser("riallinea",
                        help="ricalcola l'asse mittente dai domini, senza modello")
    ra.add_argument("--conferma", action="store_true",
                    help="senza questo flag e' una prova a vuoto")
    ra.set_defaults(f=cmd_riallinea)

    d = sub.add_parser("dimentica", help="azzera l'archivio locale")
    d.add_argument("--conferma", action="store_true",
                   help="senza questo flag e' una prova a vuoto")
    d.set_defaults(f=cmd_dimentica)
    return p


def main(argv: list[str] | None = None) -> int:
    args = costruisci_parser().parse_args(argv)
    try:
        return args.f(args)
    except KeyboardInterrupt:
        print("\nInterrotto. Il lavoro gia' fatto e' salvato nel database.")
        return 130
    except (FileNotFoundError, ValueError) as e:
        print(f"ERRORE DI CONFIGURAZIONE: {e}", file=sys.stderr)
        return 1
