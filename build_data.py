#!/usr/bin/env python3
"""
Radar Settori — generatore dei dati.

Scarica i prezzi giornalieri degli 11 ETF settoriali SPDR (più i gruppi di settings.json come i semiconduttori, SOXX)
e dei titoli dell'S&P 500, calcola per ogni settore:
  • % di titoli sopra la media mobile a 200 e a 50 sedute (ampiezza / breadth)
  • prezzo, media 200 e drawdown dal massimo a 52 settimane dell'ETF
  • la situazione attuale di ogni titolo del settore
e scrive i file JSON in data/ letti dal sito.

Uso:  python build_data.py
"""
from __future__ import annotations

import io
import json
import math
import sys
import time
import datetime as dt
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent          # tutti i file stanno nella cartella principale
sys.path.insert(0, str(ROOT))
from orari import seduta_in_corso  # noqa: E402

CONFIG_PATH = ROOT / "settings.json"
DATA_DIR = ROOT / "data"
CACHE_DIR = DATA_DIR / "cache"

UA = {"User-Agent": "Mozilla/5.0 (radar-settori; +https://github.com)"}
WIKI_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
CONSTITUENTS_CSV = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
MEMBERSHIP_CSV = "https://raw.githubusercontent.com/fja05680/sp500/master/sp500_ticker_start_end.csv"

# Classificazione settoriale di Yahoo -> settore GICS (serve solo per gli ex membri dell'indice)
YAHOO_TO_GICS = {
    "Technology": "Information Technology",
    "Communication Services": "Communication Services",
    "Consumer Cyclical": "Consumer Discretionary",
    "Consumer Defensive": "Consumer Staples",
    "Energy": "Energy",
    "Financial Services": "Financials",
    "Healthcare": "Health Care",
    "Industrials": "Industrials",
    "Basic Materials": "Materials",
    "Real Estate": "Real Estate",
    "Utilities": "Utilities",
}

Interval = Tuple[pd.Timestamp, Optional[pd.Timestamp]]


ETF_INDICE = "SPY"


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def yahoo_symbol(ticker: str) -> str:
    return ticker.strip().upper().replace(".", "-")


def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Composizione dell'indice
# ---------------------------------------------------------------------------

def fetch_current_constituents() -> pd.DataFrame:
    """Titoli attuali dell'S&P 500 con settore GICS. Colonne: ticker, nome, gics, aggiunto."""
    frames = []
    try:
        html = requests.get(WIKI_URL, headers=UA, timeout=30).text
        t = pd.read_html(io.StringIO(html))[0]
        frames.append(t)
        log(f"Composizione attuale da Wikipedia: {len(t)} titoli")
    except Exception as e:  # noqa: BLE001
        log(f"Wikipedia non disponibile ({e}); uso il CSV di riserva")
    if not frames:
        txt = requests.get(CONSTITUENTS_CSV, headers=UA, timeout=30).text
        t = pd.read_csv(io.StringIO(txt))
        frames.append(t)
        log(f"Composizione attuale dal CSV: {len(t)} titoli")
    t = frames[0]
    out = pd.DataFrame({
        "ticker": t["Symbol"].astype(str).map(yahoo_symbol),
        "nome": t["Security"].astype(str),
        "gics": t["GICS Sector"].astype(str),
        # sottosettore GICS: serve ai gruppi più stretti di un settore (i semiconduttori di SOXX)
        "sotto": t["GICS Sub-Industry"].astype(str) if "GICS Sub-Industry" in t.columns else None,
        "aggiunto": pd.to_datetime(t.get("Date added", pd.Series([None] * len(t))), errors="coerce"),
    })
    return out.drop_duplicates("ticker").reset_index(drop=True)


def fetch_membership_intervals() -> Dict[str, List[Interval]]:
    """Periodi di appartenenza all'S&P 500 per ogni ticker (dataset pubblico fja05680/sp500)."""
    txt = requests.get(MEMBERSHIP_CSV, headers=UA, timeout=30).text
    return parse_membership(txt)


def parse_membership(csv_text: str) -> Dict[str, List[Interval]]:
    df = pd.read_csv(io.StringIO(csv_text))
    df["start_date"] = pd.to_datetime(df["start_date"], errors="coerce")
    df["end_date"] = pd.to_datetime(df["end_date"], errors="coerce")
    out: Dict[str, List[Interval]] = {}
    for row in df.itertuples(index=False):
        if pd.isna(row.start_date):
            continue
        end = None if pd.isna(row.end_date) else row.end_date
        out.setdefault(yahoo_symbol(str(row.ticker)), []).append((row.start_date, end))
    return out


def reconcile_membership(current: pd.DataFrame,
                         intervals: Dict[str, List[Interval]],
                         point_in_time: bool) -> Dict[str, List[Interval]]:
    """Allinea i periodi storici con la composizione attuale (che fa fede per l'oggi)."""
    far_past = pd.Timestamp("1900-01-01")
    cur = set(current["ticker"])
    last_known = max((e for iv in intervals.values() for _, e in iv if e is not None),
                     default=pd.Timestamp.today().normalize())
    result: Dict[str, List[Interval]] = {}

    for row in current.itertuples(index=False):
        if not point_in_time:
            result[row.ticker] = [(far_past, None)]
            continue
        ivs = [tuple(i) for i in intervals.get(row.ticker, [])]
        if not pd.isna(row.aggiunto):
            # la data di ingresso della società copre anche i cambi di ticker (es. FB -> META)
            ivs.append((row.aggiunto, None))
        elif not any(e is None for _, e in ivs):
            ivs.append((far_past, None))
        result[row.ticker] = ivs

    if point_in_time:
        for t, ivs in intervals.items():
            if t in cur:
                continue
            # un ticker non più nell'indice: chiudo eventuali periodi rimasti aperti
            result[t] = [(s, e if e is not None else last_known) for s, e in ivs]
    return result


def membership_mask(index: pd.DatetimeIndex, ivs: Iterable[Interval]) -> np.ndarray:
    mask = np.zeros(len(index), dtype=bool)
    vals = index.values
    for s, e in ivs:
        lo = np.searchsorted(vals, np.datetime64(s), side="left")
        hi = len(index) if e is None else np.searchsorted(vals, np.datetime64(e), side="right")
        mask[lo:hi] = True
    return mask


# ---------------------------------------------------------------------------
# Prezzi
# ---------------------------------------------------------------------------

def _extract_field(df: pd.DataFrame, field: str, tickers: List[str]) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    if isinstance(df.columns, pd.MultiIndex):
        lv0 = df.columns.get_level_values(0)
        if field in set(lv0):
            sub = df[field]
        else:  # group_by="ticker"
            sub = df.xs(field, axis=1, level=1, drop_level=True)
    else:
        if field not in df.columns:
            return pd.DataFrame()
        sub = df[[field]].rename(columns={field: tickers[0]})
    if isinstance(sub, pd.Series):
        sub = sub.to_frame(tickers[0])
    return sub


def yahoo_downloader(tickers: List[str], start: str, fields=("Close", "Adj Close"),
                     batch: int = 60) -> Dict[str, pd.DataFrame]:
    """Scarica i prezzi da Yahoo Finance a blocchi, con qualche tentativo in caso di errore."""
    import yfinance as yf

    parts: Dict[str, List[pd.DataFrame]] = {f: [] for f in fields}
    tickers = sorted(set(tickers))
    for i in range(0, len(tickers), batch):
        chunk = tickers[i:i + batch]
        for attempt in range(4):
            try:
                df = yf.download(chunk, start=start, auto_adjust=False, actions=False,
                                 group_by="column", threads=True, progress=False,
                                 timeout=30, multi_level_index=True)
                break
            except Exception as e:  # noqa: BLE001
                wait = 5 * 3 ** attempt
                log(f"  errore download ({e}); riprovo tra {wait}s")
                time.sleep(wait)
        else:
            df = pd.DataFrame()
        for f in fields:
            sub = _extract_field(df, f, chunk)
            if not sub.empty:
                parts[f].append(sub)
        log(f"  prezzi {min(i + batch, len(tickers))}/{len(tickers)}")
        time.sleep(1.0)
    out = {}
    for f in fields:
        if parts[f]:
            frame = pd.concat(parts[f], axis=1)
            frame = frame.loc[:, ~frame.columns.duplicated()]
            frame.index = pd.to_datetime(frame.index).tz_localize(None).normalize()
            out[f] = frame.sort_index()
        else:
            out[f] = pd.DataFrame()
    return out


def yahoo_sector_lookup(tickers: List[str], limit: int = 200) -> Dict[str, Optional[str]]:
    """Settore (convertito in GICS) per i ticker non più nell'indice."""
    import yfinance as yf

    found: Dict[str, Optional[str]] = {}
    for n, t in enumerate(tickers[:limit]):
        try:
            info = yf.Ticker(t).get_info() or {}
            found[t] = YAHOO_TO_GICS.get(info.get("sector") or "")
        except Exception:  # noqa: BLE001
            continue  # ci riprova al prossimo aggiornamento
        if n % 25 == 24:
            log(f"  settori ex membri {n + 1}/{min(len(tickers), limit)}")
        time.sleep(0.4)
    return found


def yahoo_industry_lookup(tickers: List[str], limit: int = 200) -> Dict[str, Optional[str]]:
    """Industria di Yahoo (es. «Semiconductors») per gli ex membri: serve ai gruppi definiti da un sottosettore."""
    import yfinance as yf

    found: Dict[str, Optional[str]] = {}
    for t in tickers[:limit]:
        try:
            info = yf.Ticker(t).get_info() or {}
            found[t] = info.get("industry") or None
        except Exception:  # noqa: BLE001
            continue  # ci riprova al prossimo aggiornamento
        time.sleep(0.4)
    return found


def componenti_del_gruppo(sec: dict) -> Dict[str, str]:
    """Un gruppo definito dalla composizione del suo ETF (\"componenti\" in settings.json, come SOXX):
    ticker di Yahoo -> nome. Vuoto per i settori definiti dalle azioni dell'S&P 500."""
    return {yahoo_symbol(c["t"]): c.get("nome") or c["t"] for c in (sec.get("componenti") or [])}


def titoli_del_gruppo(sec: dict, tickers: Iterable[str], sector_of: Dict[str, Optional[str]],
                      sotto_of: Dict[str, Optional[str]]) -> List[str]:
    """Le azioni di un settore; per un gruppo più stretto (\"sottosettori\" in settings.json) solo quelle dei suoi
    sottosettori GICS, o per gli ex membri delle industrie di Yahoo corrispondenti, meno quelle in \"escludi\"."""
    if not sec.get("sottosettori"):
        return [t for t in tickers if sector_of.get(t) == sec["gics"]]
    voci = set(sec["sottosettori"]) | set(sec.get("industrie_yahoo") or [])
    fuori = set(sec.get("escludi") or [])
    return [t for t in tickers if sector_of.get(t) == sec["gics"] and sotto_of.get(t) in voci and t not in fuori]


# ---------------------------------------------------------------------------
# Calcoli
# ---------------------------------------------------------------------------

def _pct_above(closes: pd.DataFrame, members: pd.DataFrame, window: int) -> Tuple[pd.Series, pd.Series, pd.Series]:
    ma = closes.rolling(window, min_periods=window).mean()
    valid = members & closes.notna() & ma.notna()
    up = ((closes > ma) & valid).sum(axis=1)
    n = valid.sum(axis=1)
    return (up / n.replace(0, np.nan)) * 100, n, up


def breadth(closes: pd.DataFrame, members: pd.DataFrame):
    """% di titoli (tra quelli membri quel giorno) sopra la media 200, 50 e 20.
    Ritorna b200, b50, n200, sopra200, b20."""
    b200, n200, up200 = _pct_above(closes, members, 200)
    b50, _, _ = _pct_above(closes, members, 50)
    b20, _, _ = _pct_above(closes, members, 20)
    return b200, b50, n200, up200, b20


def drawdown_52w(close: pd.Series) -> pd.Series:
    peak = close.rolling(252, min_periods=1).max()
    return (close / peak - 1) * 100


def stock_snapshot(closes: pd.DataFrame, tickers: List[str], names: Dict[str, str]) -> List[dict]:
    rows = []
    for t in tickers:
        if t not in closes.columns:
            continue
        s = closes[t].dropna()
        if len(s) < 50:
            continue
        last = s.iloc[-1]
        ma200 = s.iloc[-200:].mean() if len(s) >= 200 else np.nan
        ma50 = s.iloc[-50:].mean()
        hi52 = s.iloc[-252:].max()
        rows.append({
            "t": t,
            "nome": names.get(t, t),
            "ultimo": rnd(last, 2),
            "v200": rnd((last / ma200 - 1) * 100, 1),
            "v50": rnd((last / ma50 - 1) * 100, 1),
            "dd52": rnd((last / hi52 - 1) * 100, 1),
            "data": s.index[-1].strftime("%Y-%m-%d"),
        })
    rows.sort(key=lambda r: (r["v200"] is None, -(r["v200"] or 0)))
    return rows


def rnd(x, nd: int):
    if x is None:
        return None
    try:
        xf = float(x)
    except (TypeError, ValueError):
        return None
    if math.isnan(xf) or math.isinf(xf):
        return None
    return round(xf, nd)


def to_list(series: pd.Series, nd: int) -> List[Optional[float]]:
    return [rnd(v, nd) for v in series.to_numpy()]


def yahoo_ultimi(simboli: List[str]) -> Dict[str, Tuple[pd.Timestamp, float]]:
    """Ultimo prezzo scambiato (barre da 15 minuti) con la data della seduta a New York, a gruppi di 150 titoli."""
    import build_prices
    out: Dict[str, Tuple[pd.Timestamp, float]] = {}
    for i in range(0, len(simboli), 150):
        out.update(build_prices.yahoo_last_quotes(simboli[i:i + 150], tz="America/New_York"))
    return out


def aggiungi_ultimi(px: pd.DataFrame, quotazioni: Dict[str, Tuple[pd.Timestamp, float]],
                    solo_il: Optional[pd.Timestamp] = None) -> Tuple[pd.DataFrame, int]:
    """Certe notti Yahoo mette la seduta nella serie giornaliera con ore di ritardo: per i titoli fermi alla seduta
    prima si usa l'ultimo prezzo scambiato di quel giorno (all'aggiornamento dopo arriva la chiusura vera).
    solo_il: aggiunge solo i prezzi di quella seduta. Restituisce i prezzi e quanti titoli sono stati completati."""
    px = px.copy()
    n = 0
    for sym, (giorno, prezzo) in quotazioni.items():
        if sym not in px.columns or prezzo is None or not np.isfinite(prezzo) or prezzo <= 0:
            continue
        if solo_il is not None and giorno != solo_il:
            continue
        s = px[sym].dropna()
        if s.empty or giorno <= s.index[-1]:
            continue
        if giorno not in px.index:
            px.loc[giorno] = np.nan
            px = px.sort_index()
        px.at[giorno, sym] = float(prezzo)
        n += 1
    return px, n


def scrivi_prezzi_azioni(out_path: Path, stk: pd.DataFrame, calendar: pd.DatetimeIndex, titoli: List[dict],
                         indice: Optional[pd.Series]) -> int:
    """Le chiusure degli ultimi 2-3 anni di tutte le azioni dell'indice (pagina Azioni degli USA), nella stessa forma
    di data/prezzi_europa.json: un calendario comune e, per ogni azione, i prezzi dal suo primo giorno."""
    inizio = pd.Timestamp(f"{calendar[-1].year - 2}-01-01")
    cal = calendar[calendar >= inizio]

    def cifre(v) -> Optional[float]:
        try:
            x = float(v)
        except (TypeError, ValueError):
            return None
        return float(f"{x:.5g}") if np.isfinite(x) else None

    def serie(s: pd.Series) -> Optional[dict]:
        s = s.reindex(cal)
        if s.notna().sum() < 20:
            return None
        i0 = int(np.argmax(s.notna().to_numpy()))
        return {"i0": i0, "prezzi": [cifre(v) for v in s.iloc[i0:]]}

    uscita, mancanti = [], []
    for x in titoli:
        s = serie(stk[x["t"]]) if x["t"] in stk.columns else None
        if s:
            uscita.append({**x, **s})
        else:
            mancanti.append(x["t"])
    indici = []
    if indice is not None:
        s = serie(indice)
        if s:
            indici.append({"nome": "S&P 500", "yahoo": ETF_INDICE, "paese": "USA", **s})
    payload = {
        "aggiornato": cal[-1].strftime("%Y-%m-%d"),
        "generato": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "date": [d.strftime("%Y-%m-%d") for d in cal],
        "indici": indici, "titoli": uscita, "cambi": {}, "mancanti": mancanti,
    }
    tmp = out_path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(out_path)
    return len(uscita)


# ---------------------------------------------------------------------------
# Orchestrazione
# ---------------------------------------------------------------------------

def build(cfg: dict,
          current: pd.DataFrame,
          intervals: Dict[str, List[Interval]],
          downloader: Callable[..., Dict[str, pd.DataFrame]],
          sector_lookup: Callable[[List[str]], Dict[str, Optional[str]]],
          out_dir: Path = DATA_DIR,
          adesso: Optional[pd.Timestamp] = None,
          ultimi: Optional[Callable[[List[str]], Dict[str, Tuple[pd.Timestamp, float]]]] = None,
          industry_lookup: Optional[Callable[[List[str]], Dict[str, Optional[str]]]] = None) -> dict:
    sectors = cfg["settori"]
    etfs = [s["etf"] for s in sectors]
    # gli 11 settori sono indispensabili; un gruppo in più (\"parte_di\", come SOXX) se manca si salta
    etfs_base = [s["etf"] for s in sectors if not s.get("parte_di")]
    point_in_time = bool(cfg.get("includi_ex_membri", True))
    members = reconcile_membership(current, intervals, point_in_time)

    start_hist = pd.Timestamp(cfg["inizio_storico"])
    start_dl = cfg["inizio_download"]
    cur_set = set(current["ticker"])
    ex_members = sorted(t for t, ivs in members.items()
                        if t not in cur_set and any(e is None or e >= start_hist for _, e in ivs))

    # 1) ETF
    log(f"Scarico {len(etfs)} ETF e SPY…")
    # SPY: il prezzo dell'S&P 500 sopra lo storico dell'ampiezza (Monitor); se manca, il grafico mostra solo l'ampiezza
    etf_px = downloader(etfs + [ETF_INDICE], start_dl, fields=("Close", "Adj Close"))
    etf_close, etf_adj = etf_px["Close"], etf_px["Adj Close"]
    # la seduta appena chiusa che Yahoo non ha ancora nella serie giornaliera: dagli ultimi prezzi scambiati
    # (per l'ultima seduta la chiusura rettificata è uguale alla chiusura)
    if ultimi is not None:
        try:
            q = ultimi(etfs + [ETF_INDICE])
            etf_close, n_ult = aggiungi_ultimi(etf_close, q)
            etf_adj, _ = aggiungi_ultimi(etf_adj, q)
            if n_ult:
                log(f"  {n_ult} ETF completati con l'ultimo prezzo scambiato (la chiusura non era ancora nella serie)")
        except Exception as e:  # noqa: BLE001
            log(f"  ultimi prezzi degli ETF non disponibili ({e})")
    missing = [e for e in etfs_base if e not in etf_close.columns or etf_close[e].dropna().empty]
    if missing:
        raise RuntimeError(f"ETF senza dati: {missing}")
    extra_mancanti = [e for e in etfs if e not in etfs_base and (e not in etf_close.columns or etf_close[e].dropna().empty)]
    if extra_mancanti:
        log(f"ETF senza dati, gruppi saltati: {extra_mancanti}")
    etfs = [e for e in etfs if e not in extra_mancanti]
    calendar = etf_close.dropna(how="all").index
    # le regole usano le chiusure: se Wall Street è ancora aperta, la seduta di oggi non si pubblica
    in_corso = seduta_in_corso("NYSE", adesso)
    if in_corso is not None and len(calendar) and calendar[-1] >= in_corso:
        log(f"Seduta del {in_corso:%Y-%m-%d} ancora aperta a Wall Street: si pubblicano le chiusure fino al giorno prima")
        calendar = calendar[calendar < in_corso]
    # una seduta si pubblica solo se ce l'hanno tutti gli ETF dei settori (gli ultimi prezzi possono arrivare solo per alcuni)
    for _ in range(3):
        if len(calendar) > 250 and etf_close.loc[calendar[-1], etfs].isna().any():
            log(f"Seduta {calendar[-1]:%Y-%m-%d} senza il prezzo di tutti gli ETF: non viene pubblicata")
            calendar = calendar[:-1]

    # 2) Titoli
    # le azioni dei gruppi definiti dalla composizione del loro ETF (SOXX) che non sono nell'S&P 500 (TSMC, ASML…)
    componenti_di = {s["etf"]: componenti_del_gruppo(s) for s in sectors if s.get("componenti")}
    extra = sorted({t for c in componenti_di.values() for t in c} - cur_set - set(ex_members))
    universe = sorted(cur_set | set(ex_members) | set(extra))
    log(f"Scarico {len(universe)} titoli ({len(cur_set)} attuali, {len(ex_members)} ex membri, "
        f"{len(extra)} fuori dall'S&P 500 per i gruppi definiti dal loro ETF)…")
    stk = downloader(universe, start_dl, fields=("Close",))["Close"]
    stk = stk.reindex(calendar)
    # i titoli a cui manca l'ultima seduta: l'ultimo prezzo scambiato di quel giorno
    if ultimi is not None and len(calendar):
        try:
            senza = [t for t in stk.columns if (t in cur_set or t in extra) and pd.isna(stk.at[calendar[-1], t]) and stk[t].notna().any()]
            if senza:
                stk, n_ult = aggiungi_ultimi(stk, ultimi(senza), solo_il=calendar[-1])
                stk = stk.reindex(calendar)
                if n_ult:
                    log(f"  {n_ult} titoli completati con l'ultimo prezzo scambiato del {calendar[-1]:%Y-%m-%d}")
        except Exception as e:  # noqa: BLE001
            log(f"  ultimi prezzi dei titoli non disponibili ({e})")
    # si pubblica una seduta solo se ha il prezzo di almeno il 99% dei membri attuali
    cur_cols = [t for t in stk.columns if t in cur_set]
    min_cov = float(cfg.get("copertura_minima", 0.99))
    while len(calendar) > 250 and cur_cols:
        cov = stk.loc[calendar[-1], cur_cols].notna().mean()
        if cov >= min_cov:
            break
        log(f"Seduta {calendar[-1]:%Y-%m-%d} incompleta ({cov:.1%} dei titoli): non viene pubblicata")
        calendar = calendar[:-1]
    stk = stk.reindex(calendar).ffill(limit=5)
    etf_close = etf_close.reindex(calendar)
    etf_adj = etf_adj.reindex(calendar)
    have = set(stk.columns[stk.notna().any()])
    coverage = len(have & cur_set) / max(1, len(cur_set))
    log(f"Copertura titoli attuali: {coverage:.1%}")
    if coverage < 0.85:
        raise RuntimeError("Troppi titoli senza prezzi: aggiornamento annullato per non salvare dati incompleti")

    # 3) Settore di ogni ticker
    sector_of: Dict[str, Optional[str]] = dict(zip(current["ticker"], current["gics"]))
    cache_file = out_dir / "cache" / "settori_ex_membri.json"
    cache: Dict[str, Optional[str]] = {}
    if cache_file.exists():
        cache = json.loads(cache_file.read_text(encoding="utf-8"))
    ex_with_data = [t for t in ex_members if t in have]
    todo = [t for t in ex_with_data if t not in cache]
    if todo:
        log(f"Cerco il settore di {len(todo)} ex membri…")
        cache.update(sector_lookup(todo))
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(dict(sorted(cache.items())), indent=0), encoding="utf-8")
    for t in ex_with_data:
        if cache.get(t):
            sector_of[t] = cache[t]

    # sottosettore di ogni ticker, per i gruppi più stretti di un settore (SOXX): GICS per i membri attuali,
    # industria di Yahoo per gli ex membri di quei settori (una volta sola, poi dalla cache)
    sotto_of: Dict[str, Optional[str]] = {}
    if "sotto" in current.columns:
        sotto_of = {t: (None if pd.isna(v) else str(v)) for t, v in zip(current["ticker"], current["sotto"])}
    madri = {s["gics"] for s in sectors if s.get("sottosettori")}
    if madri and industry_lookup is not None:
        cache_i_file = out_dir / "cache" / "industrie_ex_membri.json"
        cache_i: Dict[str, Optional[str]] = {}
        if cache_i_file.exists():
            cache_i = json.loads(cache_i_file.read_text(encoding="utf-8"))
        todo_i = [t for t in ex_with_data if sector_of.get(t) in madri and t not in cache_i]
        if todo_i:
            log(f"Cerco l'industria di {len(todo_i)} ex membri…")
            try:
                cache_i.update(industry_lookup(todo_i))
            except Exception as e:  # noqa: BLE001
                log(f"  industrie degli ex membri non disponibili ({e})")
            cache_i_file.parent.mkdir(parents=True, exist_ok=True)
            cache_i_file.write_text(json.dumps(dict(sorted(cache_i.items())), indent=0), encoding="utf-8")
        for t in ex_with_data:
            if cache_i.get(t):
                sotto_of[t] = cache_i[t]

    names = dict(zip(current["ticker"], current["nome"]))
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "settori").mkdir(parents=True, exist_ok=True)
    summary = []
    elenco_titoli: List[dict] = []
    last_date = calendar[-1]

    for sec in sectors:
        etf, gics = sec["etf"], sec["gics"]
        if etf not in etfs:
            continue
        comp = componenti_di.get(etf)
        if comp:
            # composizione attuale dell'ETF per tutta la storia: ogni azione conta da quando ha i prezzi
            tick = [t for t in comp if t in have]
            mancano = [t for t in comp if t not in have]
            if mancano:
                log(f"  {etf}: senza prezzi su Yahoo {mancano}")
        else:
            tick = [t for t in titoli_del_gruppo(sec, stk.columns, sector_of, sotto_of) if t in have]
        if not tick:
            log(f"{etf}: nessun titolo trovato, salto")
            continue
        closes = stk[tick]
        if comp:
            mem = pd.DataFrame(True, index=calendar, columns=tick)
        else:
            mem = pd.DataFrame({t: membership_mask(calendar, members.get(t, [])) for t in tick},
                               index=calendar)
        b200, b50, n200, up200, b20 = breadth(closes, mem)

        close = etf_close[etf].reindex(calendar)
        adj = etf_adj[etf].reindex(calendar)
        ma200 = close.rolling(200, min_periods=200).mean()
        dd = drawdown_52w(close.dropna()).reindex(calendar)

        keep = calendar >= start_hist
        idx = calendar[keep]
        b200_hist = b200[keep].dropna()
        pct = float(cfg.get("percentile_soglia_default", 5))
        auto_level = max(1, int(round(np.nanpercentile(b200_hist, pct)))) if len(b200_hist) else 10
        level = cfg.get("soglie", {}).get(etf, auto_level)

        current_members = tick if comp else [t for t in tick if t in cur_set]
        snap = stock_snapshot(closes[current_members], current_members, {**(comp or {}), **names})
        if not sec.get("parte_di"):      # le azioni di un gruppo più stretto restano nel loro settore (una volta sola)
            elenco_titoli.extend({"t": r["t"], "nome": r["nome"], "etf": etf} for r in snap)

        payload = {
            "etf": etf,
            "nome": sec["nome"],
            "gics": (f"{gics} · composizione dell'ETF {etf}" if comp
                     else f"{gics} · {' e '.join(sec['sottosettori'])}" if sec.get("sottosettori") else gics),
            "componenti_al": sec.get("componenti_al") if comp else None,
            "parte_di": sec.get("parte_di"),
            "nota": sec.get("nota"),
            "borsa": sec.get("borsa"),          # per il link a TradingView (gli SPDR sono su AMEX, SOXX al Nasdaq)
            "aggiornato": last_date.strftime("%Y-%m-%d"),
            "soglia_default": level,
            "simbolo_breadth": sec.get("simbolo_breadth"),
            "date": [d.strftime("%Y-%m-%d") for d in idx],
            "close": to_list(close[keep], 2),
            "adj": to_list(adj[keep], 4),
            "ma200": to_list(ma200[keep], 2),
            "dd": to_list(dd[keep], 2),
            "b200": to_list(b200[keep], 1),
            "b50": to_list(b50[keep], 1),
            "b20": to_list(b20[keep], 1),
            "n": [int(x) for x in n200[keep].to_numpy()],
            "titoli": snap,
        }
        with open(out_dir / "settori" / f"{etf}.json", "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))

        last_b200 = rnd(b200.iloc[-1], 1)
        summary.append({
            "etf": etf, "nome": sec["nome"],
            "b200": last_b200, "b50": rnd(b50.iloc[-1], 1), "b20": rnd(b20.iloc[-1], 1),
            "n": int(n200.iloc[-1]), "sopra": int(up200.iloc[-1]),
            "soglia_default": level,
            "simbolo_breadth": sec.get("simbolo_breadth"),
            "parte_di": sec.get("parte_di"),
            "dd": rnd(dd.iloc[-1], 1),
            "ultimo": rnd(close.iloc[-1], 2),
        })
        log(f"{etf}: {len(tick)} titoli nella storia, {len(current_members)} attuali, "
            f"sopra MA200 oggi {last_b200}% · soglia {level}%")

    # elenco di tutte le azioni attuali dell'indice con il loro settore (per la ricerca nel sito);
    # chi non ha ancora abbastanza prezzi resta nell'elenco con un avviso
    gics_etf = {s["gics"]: s["etf"] for s in sectors if not s.get("parte_di")}
    presenti = {r["t"] for r in elenco_titoli}
    for t, g in zip(current["ticker"], current["gics"]):
        if t not in presenti and gics_etf.get(g):
            elenco_titoli.append({"t": t, "nome": names.get(t, t), "etf": gics_etf[g], "senza_prezzi": True})
    elenco_titoli.sort(key=lambda r: r["t"])
    with open(out_dir / "titoli.json", "w", encoding="utf-8") as f:
        json.dump({"aggiornato": last_date.strftime("%Y-%m-%d"), "titoli": elenco_titoli},
                  f, ensure_ascii=False, separators=(",", ":"))
    # le chiusure di tutte le azioni dell'indice per la pagina Azioni (un di più: se non riesce, il resto si pubblica lo stesso)
    try:
        nome_settore = {s["etf"]: s["nome"] for s in sectors}
        voci = [{"t": r["t"], "nome": r["nome"], "indici": ["S&P 500"], "paese": "USA", "settore": nome_settore.get(r["etf"], ""),
                 "valuta": "USD"} for r in elenco_titoli if not r.get("senza_prezzi")]
        n_az = scrivi_prezzi_azioni(out_dir / "prezzi_sp500.json", stk, calendar, voci,
                                    etf_close[ETF_INDICE] if ETF_INDICE in etf_close.columns else None)
        log(f"Prezzi delle azioni per la pagina Azioni: {n_az}")
    except Exception as e:  # noqa: BLE001
        log(f"Prezzi delle azioni non aggiornati ({e})")
    senza = sum(1 for r in elenco_titoli if r.get("senza_prezzi"))
    log(f"Elenco titoli: {len(elenco_titoli)} azioni" + (f", {senza} ancora senza prezzi sufficienti" if senza else ""))

    # ampiezza dell'intero indice (tutti i membri con prezzi, qualunque settore)
    all_tick = [t for t in stk.columns if t in have and t in members]   # solo l'S&P 500, senza le azioni in più dei gruppi
    mem_all = pd.DataFrame({t: membership_mask(calendar, members.get(t, [])) for t in all_tick}, index=calendar)
    i200, i50, in200, iup200, i20 = breadth(stk[all_tick], mem_all)
    keep = calendar >= pd.Timestamp(cfg["inizio_storico"])
    indice = {
        "nome": "S&P 500",
        "simbolo_breadth": "S5TH",
        "aggiornato": last_date.strftime("%Y-%m-%d"),
        "date": [d.strftime("%Y-%m-%d") for d in calendar[keep]],
        "b200": to_list(i200[keep], 1),
        "b50": to_list(i50[keep], 1),
        "b20": to_list(i20[keep], 1),
        "n": [int(x) for x in in200[keep].to_numpy()],
    }
    if ETF_INDICE in etf_close.columns and etf_close[ETF_INDICE].notna().sum() > 200:
        indice["close"] = to_list(etf_close[ETF_INDICE].reindex(calendar)[keep], 2)
        indice["prezzo"] = f"S&P 500 (ETF {ETF_INDICE})"
    with open(out_dir / "indice.json", "w", encoding="utf-8") as f:
        json.dump(indice, f, ensure_ascii=False, separators=(",", ":"))

    meta = {
        "aggiornato": last_date.strftime("%Y-%m-%d"),
        "generato": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "settori": summary,
        "fonti": {
            "prezzi": "Yahoo Finance (yfinance)",
            "composizione": "Wikipedia · datasets/s-and-p-500-companies · fja05680/sp500",
        },
        "punto_nel_tempo": point_in_time,
        "indice": {"b200": rnd(i200.iloc[-1], 1), "b50": rnd(i50.iloc[-1], 1), "n": int(in200.iloc[-1])},
        "parametri": cfg.get("parametri", {}),
    }
    with open(out_dir / "meta.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    return meta


def aggiorna_stati(out_dir: Path = DATA_DIR) -> bool:
    """Riepilogo degli stati per l'avviso del mattino (data/stati.json), calcolato con signals.js."""
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        log("Node non disponibile: stati.json non aggiornato")
        return False
    try:
        r = subprocess.run([node, str(ROOT / "stati.js"), str(out_dir)], capture_output=True, text=True, timeout=180)
    except Exception as e:  # noqa: BLE001
        log(f"stati.json non aggiornato ({e})")
        return False
    if r.returncode != 0:
        log(f"stati.json non aggiornato: {(r.stderr or r.stdout).strip()[:300]}")
        return False
    log(r.stdout.strip())
    return True


def main() -> int:
    import salute
    with salute.ascolta(sys.modules[__name__]) as reg:
        try:
            meta = _main()
        except Exception as e:  # noqa: BLE001
            log(f"ERRORE: {e}")
            meta = None
    if meta:
        salute.registra("usa-ampiezza", True, avvisi=reg.avvisi, aggiornato=meta.get("aggiornato"),
                        settori=len(meta.get("settori") or []),
                        titoli=sum(int(s.get("n") or 0) for s in meta.get("settori") or []) or None)
    else:
        salute.registra("usa-ampiezza", False, reg.ultimo, avvisi=reg.avvisi)
    return 0 if meta else 1


def _main() -> Optional[dict]:
    cfg = load_config()
    current = fetch_current_constituents()
    try:
        intervals = fetch_membership_intervals() if cfg.get("includi_ex_membri", True) else {}
    except Exception as e:  # noqa: BLE001
        log(f"Storico composizione non disponibile ({e}): uso solo i titoli attuali")
        intervals = {}
    try:
        meta = build(cfg, current, intervals, yahoo_downloader, yahoo_sector_lookup, ultimi=yahoo_ultimi,
                     industry_lookup=yahoo_industry_lookup)
    except RuntimeError as e:
        log(f"ERRORE: {e}")
        return None
    log(f"Fatto. Dati al {meta['aggiornato']}.")
    aggiorna_stati()
    return meta


if __name__ == "__main__":
    sys.exit(main())
