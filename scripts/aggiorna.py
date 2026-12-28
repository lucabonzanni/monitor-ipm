#!/usr/bin/env python3
"""Aggiorna il monitor IPM: scarica i PDF nuovi, li legge, controlla i numeri e rigenera i CSV del sito.

Uso (dalla cartella principale del repository):
    python scripts/aggiorna.py                 # controllo quotidiano (prime 3 pagine dell'elenco)
    python scripts/aggiorna.py --backfill      # scorre TUTTO l'archivio (la prima volta)
    python scripts/aggiorna.py --no-scrape     # non va sul sito: rilegge solo i PDF già in data/pdf
    python scripts/aggiorna.py --verifica-pdf  # in più: riscarica i PDF già noti e controlla se il ministero li ha rettificati

Codici di uscita (il workflow di GitHub segnala come "fallito" qualunque codice diverso da 0 e ti manda una mail):
    0  tutto regolare
    2  problema con il sito del Ministero (accesso bloccato o pagine cambiate)
    3  almeno un documento è stato escluso perché non supera i controlli o non è leggibile
    4  novità da guardare, ma i dati pubblicati sono regolari: una sezione di un documento è stata esclusa
       (avviso nuovo, mostrato sul sito) oppure il ministero ha rettificato un PDF già acquisito.
       Compare una volta sola: dal giorno dopo l'avviso è "noto" e il workflow torna verde.

Scrittura sicura: tutti i file vengono prima costruiti in una cartella temporanea e copiati in docs/data solo a
lavoro finito. Se qualcosa va storto a metà, il sito resta com'era (niente CSV a metà aggiornati).
"""
import argparse
import csv
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ipm_parser as P  # noqa: E402
import scraper as S  # noqa: E402
import serie_annuali as SA  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PDF_DIR = ROOT / "data" / "pdf"
REGISTRO = ROOT / "data" / "fonti.csv"
OUT = ROOT / "docs" / "data"


def intestazione_esistente(nome):
    """Intestazione del file con questo nome già pubblicato in docs/data (None se non c'è)."""
    p = OUT / nome
    if not p.exists():
        return None
    with open(p, newline="", encoding="utf-8") as fh:
        return next(csv.reader(fh), None)


def scrivi_csv(path, rows, campi=None):
    """Scrive il CSV anche quando non ci sono righe: in quel caso resta almeno l'intestazione, presa dal file
    già pubblicato (così un file non resta mai fermo ai dati di una elaborazione precedente)."""
    rows = list(rows)
    if not rows and not campi:
        campi = intestazione_esistente(Path(path).name)
        if not campi:
            return
    campi = campi or list(rows[0].keys())
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=campi)
        w.writeheader()
        w.writerows(rows)


# Sezioni "opzionali" di un documento: se il loro controllo fallisce il documento resta (le presenze sono giuste),
# ma quella sezione non viene pubblicata e la cosa è dichiarata sul sito (stato.json -> "avvisi").
SEZIONI = {
    "ingressi_naz": "ingressi per nazionalità",
    "trasf_adulti": "trasferimenti verso strutture per adulti",
    "media_naz": "presenza media per nazionalità",
    "delitti": "reati",
}

# Cadenza dei dati mostrati: fino a quest'anno (compreso) solo i documenti semestrali (30 giugno e 31 dicembre);
# dopo, tutti i documenti disponibili (quindicinali). I documenti fuori cadenza restano in archivio ma non nei grafici.
ULTIMO_ANNO_SEMESTRALE = 2025
DATE_SEMESTRALI = ("06-30", "12-31")


def costruisci(build, log=print):
    """Legge tutti i PDF in data/pdf e scrive i CSV nella cartella `build` (NON in docs/data: li pubblica `pubblica`).
    Restituisce (date, esclusi, avvisi): `esclusi` = documenti scartati o serie annuali non aggiornate (problemi veri);
    `avvisi` = sezioni di documenti inclusi che non hanno superato il controllo e non sono pubblicate."""
    build = Path(build)
    for nome in (SA.FILE_STORICA, SA.FILE_TRASF):  # le serie annuali si aggiornano "in coda" ai file già pubblicati
        if (OUT / nome).exists():
            shutil.copyfile(OUT / nome, build / nome)
    esclusi, avvisi, documenti, tutti_controlli = [], [], [], []
    validi = {}  # data_rif -> doc
    visti_md5 = {}
    for p in sorted(PDF_DIR.glob("*.pdf")):
        md5 = hashlib.md5(p.read_bytes()).hexdigest()
        if md5 in visti_md5:
            documenti.append(dict(file=p.name, data_rif="", formato="", stato="duplicato", nota=f"identico a {visti_md5[md5]}"))
            continue
        visti_md5[md5] = p.name
        try:
            doc = P.parse_pdf(p)
        except P.ParseError as e:
            esclusi.append(dict(file=p.name, motivo=f"non leggibile: {e}"))
            documenti.append(dict(file=p.name, data_rif="", formato="", stato="escluso", nota=str(e)))
            continue
        except Exception as e:  # errore imprevisto: non deve fermare gli altri documenti
            esclusi.append(dict(file=p.name, motivo=f"errore imprevisto: {e!r}"))
            documenti.append(dict(file=p.name, data_rif="", formato="", stato="escluso", nota=repr(e)))
            traceback.print_exc()
            continue
        for gruppo, nome, ok, det in doc["checks"]:
            tutti_controlli.append(dict(data_rif=doc["data_rif"], file=p.name, gruppo=gruppo, controllo=nome,
                                        esito="OK" if ok else "FALLITO", dettaglio=det))
        ok_pres = all(ok for g, _, ok, _ in doc["checks"] if g == "presenti")
        ok_del = all(ok for g, _, ok, _ in doc["checks"] if g == "delitti")
        doc["ok_presenti"], doc["ok_delitti"] = ok_pres, ok_del
        if not ok_pres:
            motivo = "; ".join(f"{n} ({d})" for g, n, ok, d in doc["checks"] if g == "presenti" and not ok)
            esclusi.append(dict(file=p.name, motivo=f"controlli sui presenti falliti: {motivo}"))
            documenti.append(dict(file=p.name, data_rif=doc["data_rif"], formato=doc["formato"], stato="escluso", nota=motivo))
            continue
        sezioni_ko = []
        for g, n, ok, d_ in doc["checks"]:
            if g != "presenti" and not ok and g not in sezioni_ko:
                sezioni_ko.append(g)
        doc["sezioni_ko"] = sezioni_ko
        for g in sezioni_ko:
            avvisi.append(dict(file=p.name, data_rif=doc["data_rif"], sezione=g,
                               motivo=f"{SEZIONI.get(g, g)}: i controlli di coerenza non sono passati, sezione non pubblicata"))
        d = doc["data_rif"]
        if d in validi:  # due file con la stessa data di riferimento: tengo il "convalidato", altrimenti l'ultimo
            vecchio = validi[d]
            nuovo_conv = "convalid" in p.name.lower()
            vecchio_conv = "convalid" in vecchio["file"].lower()
            tieni_nuovo = (nuovo_conv and not vecchio_conv) or (nuovo_conv == vecchio_conv)
            perso = vecchio if tieni_nuovo else doc
            tenuto = doc if tieni_nuovo else vecchio
            if perso["serie"] == tenuto["serie"]:
                log(f"  doppione (stessi dati) scartato: {perso['file']}")  # innocuo: non è un problema
            else:  # stessa data ma numeri diversi (rettifica?): va guardato a mano
                esclusi.append(dict(file=perso["file"], motivo=f"stessa data di riferimento ({d}) di {tenuto['file']} ma con numeri diversi: scartato"))
            documenti.append(dict(file=perso["file"], data_rif=d, formato=perso["formato"], stato="scartato",
                                  nota="stessa data di riferimento di un altro file"))
            if not tieni_nuovo:
                continue
        validi[d] = doc

    for d in sorted(validi):
        if int(d[:4]) <= ULTIMO_ANNO_SEMESTRALE and d[5:] not in DATE_SEMESTRALI:
            doc = validi.pop(d)
            log(f"  fuori cadenza (non mostrato): {doc['file']} ({d})")
            documenti.append(dict(file=doc["file"], data_rif=d, formato=doc["formato"], stato="fuori cadenza",
                                  nota="fino al %d si usano solo i documenti semestrali" % ULTIMO_ANNO_SEMESTRALE))

    # serie storiche annuali: a fine anno si aggiungono da sole dal bollettino del 31 dicembre convalidato
    anni_presenti = SA.anni_in_file(build / SA.FILE_STORICA)
    righe_s, righe_t, problemi_annuali = SA.righe_da_documenti(validi, anni_presenti=anni_presenti)
    esclusi.extend(problemi_annuali)
    for anno in SA.aggiorna_file(build, righe_s, righe_t):
        log(f"  serie annuale {anno} aggiornata dal bollettino del 31 dicembre")

    date = sorted(validi)
    serie, presenze, eta, ns, dl_full, dl_target = [], [], [], [], [], []
    for d in date:
        doc = validi[d]
        serie.append(doc["serie"])
        presenze += doc["presenze_ipm"]
        eta += doc["ipm_eta"]
        ns += doc["naz_sesso_eta"]
        if doc["ok_delitti"] and "_delitti_raw" in doc:
            f, t = P.delitti_rows(doc)
            dl_full += f
            dl_target += t
        documenti.append(dict(file=doc["file"], data_rif=d, formato=doc["formato"], stato="incluso",
                              nota="; ".join(f"{SEZIONI.get(g, g)} esclusi" for g in doc["sezioni_ko"])))
    scrivi_csv(build / "serie_nazionale.csv", serie)
    scrivi_csv(build / "presenze_ipm.csv", presenze)
    scrivi_csv(build / "ipm_eta.csv", eta)
    scrivi_csv(build / "nazionalita_sesso_eta.csv", ns)
    scrivi_csv(build / "delitti_selezionati.csv", dl_target)
    scrivi_csv(build / "delitti_completo.csv", dl_full)
    scrivi_csv(build / "controlli.csv", tutti_controlli)
    documenti.sort(key=lambda r: (r["data_rif"], r["file"]))
    scrivi_csv(build / "documenti.csv", documenti, ["data_rif", "file", "formato", "stato", "nota"])
    # gli avvisi riguardano solo i documenti che finiscono davvero nei grafici
    avvisi = [a for a in avvisi if a["data_rif"] in validi and validi[a["data_rif"]]["file"] == a["file"]]
    avvisi.sort(key=lambda a: (a["data_rif"], a["sezione"]))
    return date, esclusi, avvisi


def stato_precedente():
    try:
        return json.loads((OUT / "stato.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def scrivi_stato(build, date, esclusi, avvisi, rettifiche, nota_sito=""):
    stato = dict(
        verificato_il=time.strftime("%Y-%m-%d", time.gmtime()),
        ultimo_dato_riferito_al=date[-1] if date else None,
        primo_dato_riferito_al=date[0] if date else None,
        documenti_inclusi=len(date),
        documenti_con_problemi=esclusi,
        avvisi=avvisi,
        rettifiche=rettifiche,
        nota_sito=nota_sito,
    )
    (Path(build) / "stato.json").write_text(json.dumps(stato, ensure_ascii=False, indent=2), encoding="utf-8")


def pubblica(build, out=None):
    """Copia tutti i file costruiti in docs/data in due tempi (prima copie accanto, poi sostituzioni): così il
    sito non resta mai con una parte dei file nuovi e una parte vecchi."""
    out = Path(out or OUT)
    out.mkdir(parents=True, exist_ok=True)
    coppie = []
    for f in sorted(Path(build).iterdir()):
        if f.is_file():
            tmp = out / (f.name + ".tmp")
            shutil.copyfile(f, tmp)
            coppie.append((tmp, out / f.name))
    for tmp, dest in coppie:
        os.replace(tmp, dest)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", action="store_true", help="legge tutte le pagine dell'archivio")
    ap.add_argument("--no-scrape", action="store_true", help="non va sul sito: rilegge solo i PDF locali")
    ap.add_argument("--verifica-pdf", action="store_true",
                    help="riscarica i PDF già noti e controlla se il ministero li ha rettificati (da usare ogni tanto)")
    ap.add_argument("--pages", type=int, default=3, help="pagine dell'elenco nel controllo quotidiano")
    a = ap.parse_args()

    prec = stato_precedente()
    codice, nota_sito, rettificati = 0, "", []
    if not a.no_scrape:
        try:
            nuovi = S.aggiorna_archivio(PDF_DIR, REGISTRO, pagine_max=a.pages, backfill=a.backfill)
            print(f"PDF nuovi scaricati: {len(nuovi)}")
            if a.verifica_pdf:
                rettificati, _ = S.verifica_pdf_noti(PDF_DIR, REGISTRO)
        except S.ScraperError as e:
            print(f"ERRORE SITO: {e}")
            nota_sito = f"ultimo controllo del sito non riuscito: {e}"
            codice = 2

    oggi = time.strftime("%Y-%m-%d", time.gmtime())
    rettifiche = list(prec.get("rettifiche", []))
    for nome in rettificati:
        rettifiche.append(dict(file=nome, rilevata_il=oggi))
    rettifiche = rettifiche[-10:]

    build = Path(tempfile.mkdtemp(prefix="ipm_build_"))
    try:
        date, esclusi, avvisi = costruisci(build)
        if not date:
            print("ERRORE: nessun documento valido: non pubblico nulla, i dati online restano quelli di prima")
            sys.exit(3)
        scrivi_stato(build, date, esclusi, avvisi, rettifiche, nota_sito)
        pubblica(build)
    finally:
        shutil.rmtree(build, ignore_errors=True)

    print(f"documenti inclusi: {len(date)}  ({date[0] if date else '-'} → {date[-1] if date else '-'})")
    for e in esclusi:
        print(f"  PROBLEMA: {e['file']}: {e['motivo']}")
    noti = {(x["file"], x["sezione"]) for x in prec.get("avvisi", [])}
    nuovi_avvisi = [x for x in avvisi if (x["file"], x["sezione"]) not in noti]
    for x in avvisi:
        print(f"  AVVISO{' (nuovo)' if x in nuovi_avvisi else ''}: {x['file']}: {x['motivo']}")
    for nome in rettificati:
        print(f"  RETTIFICA: {nome} sostituito dalla versione nuova del ministero (la precedente è in data/pdf/_versioni_precedenti)")
    if esclusi and codice == 0:
        codice = 3
    elif (nuovi_avvisi or rettificati) and codice == 0:
        codice = 4
    sys.exit(codice)


if __name__ == "__main__":
    main()
