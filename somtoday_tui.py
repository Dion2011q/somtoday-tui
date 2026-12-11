#!/usr/bin/env python3
"""somtoday-tui: toon je Somtoday-rooster (.ics-bestand) in de terminal.

Gebruik: zet je .ics-bestand in dezelfde map als dit programma (of in de map
waar je het start) en start `somtoday-tui`. Een ander .ics-bestand erin zetten
werkt direct; het programma laadt het nieuwste bestand automatisch opnieuw.
"""

from __future__ import annotations

import os
import re
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import icalendar
from rich.style import Style
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import Screen
from textual.widgets import Footer, Static

# ----------------------------------------------------------------- instellingen
SLOT_MIN = 10          # 1 terminalregel = 10 minuten (een les van 30 min = 3 regels)
GUTTER = 6             # breedte van de tijdkolom links
STANDAARD_TZ = "Europe/Amsterdam"

DAGEN = ["Maandag", "Dinsdag", "Woensdag", "Donderdag", "Vrijdag", "Zaterdag", "Zondag"]
MAANDEN = ["", "Januari", "Februari", "Maart", "April", "Mei", "Juni", "Juli",
           "Augustus", "September", "Oktober", "November", "December"]

# Woorden waardoor een les oranje (met "!") wordt getoond.
OPVALLEND = re.compile(r"toets|tentamen|proefwerk|schriftelijk|wijziging|gewijzigd|vervang", re.I)
VERVALLEN = re.compile(r"vervallen|valt uit|uitval", re.I)
# "h108 - h4hvnetl1 - dkn": begint met een lokaalcode
LOKAAL_PATROON = re.compile(r"^\S+ - ")
# Begin van een groepscode: optionele letter + cijfer, bv. "h4" in "h4hvnetl1"
KLAS_BASIS = re.compile(r"^[a-z]?\d", re.I)

DAGEN_KORT = ["ma", "di", "wo", "do", "vr", "za", "zo"]
MAANDEN_KORT = ["", "jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]

# Kaderkleuren zijn ANSI-namen: die volgen het kleurenthema van de terminal.
# De subtiele vulling is een zacht getinte achtergrond (donker/licht thema); aan/uit met `i`.
STIJLEN = {  # soort -> (kaderkleur, vulling donker, vulling licht)
    "normaal": ("bright_blue", "#16283f", "#dce9fb"),
    "opvallend": ("yellow", "#3b2a12", "#fbe9cf"),
    "activiteit": ("bright_magenta", "#2d2045", "#eadffb"),
    "vervallen": ("bright_black", "#202328", "#e9e9e9"),
}
LIJN = "dim"                      # scheidingslijnen en uurlijnen
NU_KLEUR = "bright_yellow"        # de "nu"-lijn
NU_STIJL = f"bold {NU_KLEUR}"
_NU = Style(color=NU_KLEUR, bold=True, dim=False, strike=False)


def donkere_terminal() -> bool:
    """Raad of de terminal een donker thema heeft (COLORFGBG), of forceer met SOMTODAY_THEMA."""
    forceer = os.environ.get("SOMTODAY_THEMA", "").lower()
    if forceer in ("licht", "light"):
        return False
    if forceer in ("donker", "dark"):
        return True
    try:
        bg = int(os.environ.get("COLORFGBG", "").split(";")[-1])
        return bg < 7 or bg == 8
    except ValueError:
        return True


def huidige_tijd() -> datetime:
    return datetime.now()


# --------------------------------------------------------------------- data
@dataclass
class Les:
    start: datetime
    end: datetime
    titel: str
    lokaal: str
    docent: str
    soort: str
    uur: int | None = None  # lesuurnummer, wordt achteraf berekend


def _lokaal_tijd(dt, tz: ZoneInfo) -> datetime | None:
    if not isinstance(dt, datetime):
        return None  # hele-dag-afspraken slaan we over
    if dt.tzinfo is not None:
        return dt.astimezone(tz).replace(tzinfo=None)
    return dt


def _groepscodes(summary: str) -> list[str]:
    delen = [d.strip() for d in summary.split(" - ")]
    if len(delen) >= 3 and LOKAAL_PATROON.match(summary):
        return [c.strip() for c in ", ".join(delen[1:-1]).split(",") if c.strip()]
    return []


def leer_prefixlengte(summaries: list[str]) -> int:
    """Hoeveel letters na het cijfer horen bij de klasnaam (bv. 'hv' in 'h4hv')?

    De klasprefix is bij (bijna) alle groepen gelijk, de vakcode niet. We kiezen
    de langste prefix die nog bij minstens 60% van de groepen identiek is.
    """
    codes = [c for s in summaries for c in _groepscodes(s) if KLAS_BASIS.match(c)]
    if len(codes) < 4:  # te weinig data om de prefix betrouwbaar te leren
        return -1
    beste = 0
    for k in range(0, 4):
        prefixen = Counter()
        for c in codes:
            basis = KLAS_BASIS.match(c).end()
            if c[basis:basis + k].isalpha() and len(c[basis:basis + k]) == k:
                prefixen[c[:basis + k]] += 1
        if prefixen and prefixen.most_common(1)[0][1] / len(codes) >= 0.6:
            beste = k
    return beste


def _vak_uit_groep(groep: str, prefix_k: int) -> str:
    """'h4hvnetl1' -> 'netl'. Codes zonder klasprefix (zoals 'fpw') blijven staan."""
    groep = groep.strip()
    m = KLAS_BASIS.match(groep)
    zonder = groep[m.end() + prefix_k:] if (m and prefix_k >= 0) else groep
    zonder = re.sub(r"\d+$", "", zonder)
    return zonder or groep


def _titel_en_docent(summary: str, locatie: str, prefix_k: int = 2) -> tuple[str, str, str, bool]:
    """Splits 'lokaal - groep(en) - docent' in (titel, lokaal, docent, is_les)."""
    delen = [d.strip() for d in summary.split(" - ")]
    if len(delen) >= 2 and (delen[0] == locatie or LOKAAL_PATROON.match(summary)):
        lokaal, docent, midden = delen[0], delen[-1], delen[1:-1]
        if not midden:  # "h05 - vdd": geen vak bekend
            return docent, lokaal, "", True
        vakken: list[str] = []
        for stuk in ", ".join(midden).split(","):
            vak = _vak_uit_groep(stuk, prefix_k)
            if vak and vak not in vakken:
                vakken.append(vak)
        return ", ".join(vakken), lokaal, docent, True
    return summary, locatie, "", False  # losse activiteit, bv. "Kerstactiviteit"


def parse_ics(data: bytes) -> list[Les]:
    cal = icalendar.Calendar.from_ical(data)
    lessen: list[Les] = []
    events = list(cal.walk("VEVENT"))
    prefix_k = leer_prefixlengte([str(e.get("SUMMARY", "")) for e in events])
    for ev in events:
        try:
            tz = ZoneInfo(str(ev.get("TZID") or STANDAARD_TZ))
        except Exception:  # onbekende tijdzone
            tz = ZoneInfo(STANDAARD_TZ)
        start = _lokaal_tijd(ev.decoded("DTSTART"), tz)
        if start is None:
            continue
        eind = _lokaal_tijd(ev.decoded("DTEND"), tz) if ev.get("DTEND") else None
        eind = eind or start + timedelta(minutes=30)
        summary = str(ev.get("SUMMARY", "")).strip()
        locatie = str(ev.get("LOCATION", "")).strip()
        titel, lokaal, docent, is_les = _titel_en_docent(summary, locatie, prefix_k)
        tekst = summary + " " + str(ev.get("DESCRIPTION", ""))
        if str(ev.get("STATUS", "")).upper() == "CANCELLED" or VERVALLEN.search(tekst):
            soort = "vervallen"
        elif OPVALLEND.search(tekst):
            soort = "opvallend"
        elif not is_les:
            soort = "activiteit"
        else:
            soort = "normaal"
        lessen.append(Les(start, eind, titel, lokaal, docent, soort))
    lessen.sort(key=lambda l: (l.start, l.titel))
    _nummer_lesuren(lessen)
    return lessen


def _nummer_lesuren(lessen: list[Les]) -> None:
    """Leid lesuurnummers (1e, 2e, ...) af uit de begintijden in het bestand."""
    if not lessen:
        return
    duur = Counter(int((l.end - l.start).total_seconds() // 60) for l in lessen)
    standaard = duur.most_common(1)[0][0]
    tel = Counter(f"{l.start:%H:%M}" for l in lessen
                  if int((l.end - l.start).total_seconds() // 60) == standaard)
    tijden = sorted(t for t, n in tel.items() if n >= 2)
    nummers = {t: i + 1 for i, t in enumerate(tijden)}
    for l in lessen:
        l.uur = nummers.get(f"{l.start:%H:%M}")


def tijdvenster(lessen: list[Les]) -> tuple[int, int]:
    """Eerste en laatste uur dat we tekenen, afgeleid uit de data."""
    if not lessen:
        return 8, 16
    eerste = min(l.start.hour for l in lessen)
    laatste = max((l.end - timedelta(seconds=1)).hour + 1 for l in lessen)
    return max(eerste, 0), min(max(laatste, eerste + 4), 24)


# ------------------------------------------------------------ bestand zoeken
def programma_map() -> Path:
    return Path(__file__).resolve().parent


def vind_ics(argument: str | None = None) -> Path | None:
    """Kies het .ics-bestand: opgegeven pad, anders het nieuwste in de huidige of programmamap."""
    if argument:
        p = Path(argument).expanduser()
        return p if p.is_file() else None
    kandidaten: list[Path] = []
    for map_ in dict.fromkeys([Path.cwd(), programma_map()]):
        kandidaten += [p for p in map_.glob("*.ics") if p.is_file()]
    return max(kandidaten, key=lambda p: p.stat().st_mtime) if kandidaten else None


def geen_bestand_melding() -> str:
    return (
        "Geen .ics-bestand gevonden.\n\n"
        f"Zet je Somtoday .ics-bestand in deze map:\n  {programma_map()}\n"
        "(of in de map waar je somtoday-tui start) en start het programma opnieuw."
    )


# ------------------------------------------------------------------ renderen
def _knip(tekst: str, breedte: int) -> str:
    if breedte <= 0:
        return ""
    return tekst if len(tekst) <= breedte else tekst[: max(breedte - 1, 0)] + "…"


def _links_rechts(links: str, rechts: str, breedte: int) -> str:
    if breedte <= 0:
        return ""
    if rechts and len(links) + len(rechts) + 1 > breedte:
        links = _knip(links, breedte - len(rechts) - 1)
        if len(links) + len(rechts) + 1 > breedte:  # echt te smal: alleen links
            rechts = ""
    return links + " " * max(breedte - len(links) - len(rechts), 0) + rechts


def _verdeel_banen(lessen: list[Les]) -> list[tuple[Les, int]]:
    """Overlappende lessen krijgen een eigen baan, zodat ze naast elkaar komen."""
    banen_eind: list[datetime] = []
    uit = []
    for les in lessen:
        for i, eind in enumerate(banen_eind):
            if les.start >= eind:
                banen_eind[i] = les.end
                uit.append((les, i))
                break
        else:
            banen_eind.append(les.end)
            uit.append((les, len(banen_eind) - 1))
    return uit


Seg = list  # lijst van (tekst, stijl)


def _doos_rij(les: Les, r: int, r0: int, r1: int, w: int, vulling: bool, donker: bool) -> Seg:
    """Eén regel van het kader om een les (precies `w` tekens breed)."""
    rand, vul_d, vul_l = STIJLEN[les.soort]
    bg = f" on {vul_d if donker else vul_l}" if vulling else ""
    vervallen = les.soort == "vervallen"
    kader = rand + bg
    tstijl = ("bright_black dim strike" if vervallen else f"bold {rand}") + bg
    dim = ("dim strike" if vervallen else "") + bg
    binnen = w - 2
    hoogte = r1 - r0
    if r == r0:  # bovenrand met titel links en lokaal rechts
        pre = "! " if les.soort == "opvallend" else ""
        links = f" {pre}{les.titel} "
        rechts = f" {les.lokaal} " if les.lokaal else ""
        if len(links) + len(rechts) > binnen:
            if binnen - len(rechts) >= 5:
                links = _knip(links, binnen - len(rechts))
            else:
                rechts, links = "", _knip(links, binnen)
        vul = "─" * (binnen - len(links) - len(rechts))
        return [("╭", kader), (links, tstijl), (vul, kader), (rechts, dim), ("╮", kader)]
    if r == r1 - 1 and hoogte >= 2:
        return [("╰" + "─" * binnen + "╯", kader)]
    if r == r0 + 1 and hoogte >= 3:  # lesuur + begintijd links, docent rechts
        nr = f"{les.uur}e " if les.uur else ""
        info = _links_rechts(f" {nr}{les.start:%-H:%M}", f"{les.docent} " if les.docent else "", binnen)
        return [("│", kader), (info, dim), ("│", kader)]
    return [("│", kader), (" " * binnen, dim), ("│", kader)]


def _nu_overlay(col: Seg) -> Seg:
    """Teken de gele nu-lijn dwars door een kolom heen, ook over lessen; tekst blijft leesbaar."""
    uit = []
    for tekst, stijl in col:
        basis = Style.parse(stijl) if stijl else Style()
        if not tekst.strip():
            nieuw = "━" * len(tekst)
        else:
            nieuw = re.sub(r"^ +| +$| {2,}", lambda m: "━" * len(m.group()), tekst)
            nieuw = nieuw.replace("│", "┿").replace("┄", "━").replace("─", "━")
        uit.append((nieuw, basis + _NU))
    return uit


def indeling(breedte: int, weekend: bool) -> tuple[int, int]:
    ndagen = 7 if weekend else 5
    return ndagen, max((breedte - GUTTER - 1) // ndagen, 12)


def bouw_kop(maandag: date, lessen: list[Les], weekend: bool, breedte: int, nu: datetime) -> Text:
    """De vaste dagkop (blijft staan bij scrollen)."""
    ndagen, kolom_w = indeling(breedte, weekend)
    w = kolom_w - 1
    uit = Text(no_wrap=True, overflow="crop")
    uit.append(" " * GUTTER)
    for i in range(ndagen):
        dag = maandag + timedelta(days=i)
        n = sum(1 for l in lessen if l.start.date() == dag)
        label = f" {DAGEN[i]} {dag.day}"
        rechts = f"{n} lessen " if n > 1 else ("1 les " if n == 1 else "")
        if len(label) + len(rechts) + 1 > w:
            rechts = ""
        vul = " " * (w - len(label) - len(rechts))
        uit.append("│", style=LIJN)
        if dag == nu.date():
            uit.append(label + vul + rechts, style="bold reverse")
        else:
            uit.append(label, style="bold")
            uit.append(vul)
            uit.append(rechts, style="dim")
    uit.append("│\n", style=LIJN)
    uit.append("─" * GUTTER + "".join("┼" + "─" * (kolom_w - 1) for _ in range(ndagen)) + "┤", style=LIJN)
    return uit


def bouw_rooster(maandag: date, lessen: list[Les], weekend: bool, breedte: int, nu: datetime,
                 venster: tuple[int, int], vulling: bool = True, donker: bool = True) -> tuple[Text, int | None]:
    """Het rooster zelf. Geeft (tekst, rij van 'nu' of None)."""
    start_uur, eind_uur = venster
    ndagen, kolom_w = indeling(breedte, weekend)
    n_rijen = (eind_uur - start_uur) * 60 // SLOT_MIN
    nu_rij = None
    if 0 <= (nu.date() - maandag).days < ndagen:
        rij = ((nu.hour - start_uur) * 60 + nu.minute) // SLOT_MIN
        if 0 <= rij < n_rijen:
            nu_rij = rij
    uit = Text(no_wrap=True, overflow="crop")

    dagen = []
    for i in range(ndagen):
        dag = maandag + timedelta(days=i)
        banen = _verdeel_banen([l for l in lessen if l.start.date() == dag])
        n_banen = max((b for _, b in banen), default=0) + 1
        avail = kolom_w - 3  # scheidingslijn + marge links + marge rechts
        basis = max((avail - (n_banen - 1)) // n_banen, 1)
        breedtes = [basis] * n_banen
        breedtes[-1] = max(avail - (n_banen - 1) - basis * (n_banen - 1), 1)
        raster: list[list[Seg | None]] = [[None] * n_banen for _ in range(n_rijen)]
        for les, baan in banen:
            m0 = (les.start.hour - start_uur) * 60 + les.start.minute
            m1 = (les.end.hour - start_uur) * 60 + les.end.minute
            r0 = max(m0 // SLOT_MIN, 0)
            r1 = min(max(-(-m1 // SLOT_MIN), r0 + 1), n_rijen)
            if r0 >= n_rijen:
                continue
            for r in range(r0, r1):
                raster[r][baan] = _doos_rij(les, r, r0, r1, breedtes[baan], vulling, donker)
        dagen.append((dag == nu.date(), raster, breedtes))

    for r in range(n_rijen):
        minuten = start_uur * 60 + r * SLOT_MIN
        uur_lijn = minuten % 60 == 0
        if nu_rij == r:
            uit.append(f"{nu:%-H:%M}".rjust(GUTTER - 1) + " ", style=NU_STIJL)
        else:
            uit.append((f"{minuten // 60}:00" if uur_lijn else "").rjust(GUTTER - 1) + " ", style=LIJN)
        for vandaag, raster, breedtes in dagen:
            vul, vul_stijl = ("┄", LIJN) if uur_lijn else (" ", "")
            col: Seg = [(vul, vul_stijl)]  # marge links
            for b, w in enumerate(breedtes):
                if b:
                    col.append((vul, vul_stijl))  # tussenruimte tussen banen
                col += raster[r][b] or [(vul * w, vul_stijl)]
            col.append((vul, vul_stijl))  # marge rechts
            is_nu = vandaag and r == nu_rij
            if is_nu:
                col = _nu_overlay(col)
                uit.append("●", style=NU_STIJL)
            else:
                uit.append("│", style=LIJN)
            for tekst, stijl in col:
                uit.append(tekst, style=stijl or None)
        uit.append("│\n", style=LIJN)
    return uit, nu_rij


# ------------------------------------------------------------------ statistiek
def _uren(minuten: int) -> str:
    u = minuten / 60
    return (f"{u:.1f}".rstrip("0").rstrip(".") if u != int(u) else str(int(u))).replace(".", ",")


def week_statistiek(lessen: list[Les], maandag: date, ndagen: int) -> dict:
    einde = maandag + timedelta(days=ndagen)
    week = [l for l in lessen if maandag <= l.start.date() < einde]
    per_dag: dict[date, list[Les]] = {}
    for l in week:
        per_dag.setdefault(l.start.date(), []).append(l)
    minuten = sum(int((l.end - l.start).total_seconds() // 60) for l in week)
    tussen = 0
    for dl in per_dag.values():
        dl.sort(key=lambda l: l.start)
        for a, b in zip(dl, dl[1:]):
            gat = int((b.start - a.end).total_seconds() // 60)
            if gat >= 30:  # korter dan 30 min is gewoon pauze
                tussen += gat // 30
    drukste = max(per_dag.items(), key=lambda kv: len(kv[1]), default=None)
    return {"aantal": len(week), "minuten": minuten, "tussen": tussen,
            "drukste": (DAGEN_KORT[drukste[0].weekday()], len(drukste[1])) if drukste else None}


def _wanneer(start: datetime, nu: datetime) -> str:
    minuten = int((start - nu).total_seconds() // 60)
    if start.date() == nu.date():
        over = f"{minuten} min" if minuten < 60 else f"{minuten // 60}u{minuten % 60:02d}"
        return f"{start:%-H:%M} (over {over})"
    if start.date() == nu.date() + timedelta(days=1):
        return f"morgen {start:%-H:%M}"
    return f"{DAGEN_KORT[start.weekday()]} {start.day} {MAANDEN_KORT[start.month]} {start:%-H:%M}"


def _naast(links: Text, rechts: Text, breedte: int) -> Text:
    ruimte = max(breedte - len(links.plain) - len(rechts.plain), 1)
    t = Text(no_wrap=True, overflow="ellipsis")
    t.append_text(links)
    t.append(" " * ruimte)
    t.append_text(rechts)
    return t


def bouw_topbalk(maandag: date, lessen: list[Les], weekend: bool, nu: datetime,
                 breedte: int, bestand: str) -> Text:
    ndagen = 7 if weekend else 5
    zaterdag = maandag + timedelta(days=ndagen - 1)

    # regel 1: maand/week links, datum + klok rechts
    l1 = Text()
    l1.append(MAANDEN[maandag.month], style="bold")
    l1.append(f"   Week {maandag.isocalendar().week}", style="bold")
    l1.append(f"   {maandag.day} {MAANDEN_KORT[maandag.month]} – {zaterdag.day} {MAANDEN_KORT[zaterdag.month]}", style="dim")
    r1 = Text(f"{DAGEN_KORT[nu.weekday()]} {nu.day} {MAANDEN_KORT[nu.month]}  ", style="dim")
    r1.append(f"{nu:%H:%M}", style=NU_STIJL)

    # regel 2: weekstatistieken
    st = week_statistiek(lessen, maandag, ndagen)
    l2 = Text()
    l2.append("Deze week  ", style="dim")
    l2.append(f"{st['aantal']}", style="bold")
    l2.append(" lessen · ", style="dim")
    l2.append(_uren(st["minuten"]), style="bold")
    l2.append(" uur · ", style="dim")
    l2.append(f"{st['tussen']}", style="bold")
    l2.append(" tussenuren", style="dim")
    if st["drukste"]:
        l2.append(" · drukste dag ", style="dim")
        l2.append(f"{st['drukste'][0]} ({st['drukste'][1]})", style="bold")
    # De bestandsnaam is vaak je persoonlijke token: toon alleen begin en eind.
    kort = bestand if len(bestand) <= 18 else f"{bestand[:4]}…{bestand[-10:]}"
    r2 = Text(kort, style="dim")

    # regel 3: live status (nu / straks / voortgang vandaag)
    l3 = Text()
    vandaag = [l for l in lessen if l.start.date() == nu.date()]
    l3.append("Vandaag  ", style="dim")
    if vandaag:
        klaar = sum(1 for l in vandaag if l.end <= nu)
        gevuld = round(8 * klaar / len(vandaag))
        l3.append("▰" * gevuld, style=NU_KLEUR)
        l3.append("▱" * (8 - gevuld), style="dim")
        l3.append(f" {klaar}/{len(vandaag)}", style="bold")
    else:
        l3.append("geen lessen", style="dim")
    huidig = next((l for l in lessen if l.start <= nu < l.end), None)
    if huidig:
        l3.append("  ·  Nu ", style="dim")
        l3.append(f"{huidig.titel} {huidig.lokaal}".strip(), style="bold bright_green")
        l3.append(f" (nog {int((huidig.end - nu).total_seconds() // 60) + 1} min)", style="dim")
    straks = next((l for l in lessen if l.start > nu), None)
    if straks:
        l3.append("  ·  Straks ", style="dim")
        l3.append(f"{straks.titel} {straks.lokaal}".strip(), style="bold")
        l3.append(f" {_wanneer(straks.start, nu)}", style="dim")

    uit = Text(no_wrap=True, overflow="ellipsis")
    uit.append_text(_naast(l1, r1, breedte))
    uit.append("\n")
    uit.append_text(_naast(l2, r2, breedte))
    uit.append("\n")
    uit.append_text(l3)
    return uit


# ------------------------------------------------------------------------ app
def _maandag(d: date) -> date:
    return d - timedelta(days=d.weekday())


class Topbalk(Static):
    pass


class Dagkop(Static):
    pass


class Rooster(Static):
    def on_resize(self) -> None:
        self.app.teken()


class Scroller(VerticalScroll, can_focus=False):
    """Scrollbaar gebied; geen focus, zodat de app-toetsen altijd werken."""


class HulpScherm(Screen):
    CSS = """
    HulpScherm { align: center middle; background: ansi_default; }
    #hulp { width: 62; height: auto; border: round ansi_blue; padding: 1 3; }
    """
    BINDINGS = [Binding("escape,q,question_mark,f1,enter,space", "app.pop_screen", "Sluiten")]

    TEKST = (
        "[b]somtoday-tui[/b]  [dim]sneltoetsen[/dim]\n\n"
        "[b]Navigeren[/b]\n"
        "  ← / h   → / l      vorige / volgende week\n"
        "  t                  naar vandaag\n"
        "  n                  scroll naar het huidige tijdstip\n"
        "  ↑ / k   ↓ / j      omhoog / omlaag scrollen\n"
        "  PgUp  PgDn         pagina omhoog / omlaag\n"
        "  g   G              begin / einde van de dag\n\n"
        "[b]Weergave[/b]\n"
        "  w                  weekend tonen / verbergen\n"
        "  i                  kleurvlak in lessen aan / uit\n"
        "  r                  bestand opnieuw laden\n\n"
        "[b]Overig[/b]\n"
        "  ? / F1             deze hulp\n"
        "  q                  afsluiten\n\n"
        "[dim]Druk op een toets om te sluiten[/dim]"
    )

    def compose(self) -> ComposeResult:
        yield Static(self.TEKST, id="hulp")


class SomtodayTUI(App):
    # Alles transparant ("ansi_default"): de kleuren van de terminal blijven zichtbaar.
    CSS = """
    * { background: transparent; color: ansi_default; }
    Screen { background: ansi_default; }
    Topbalk { height: 5; padding: 1 2 1 2; }
    Dagkop { height: 2; padding: 0 2; }
    Scroller { padding: 0 2 1 2;
        scrollbar-size-vertical: 1;
        scrollbar-background: transparent;
        scrollbar-background-hover: transparent;
        scrollbar-background-active: transparent;
        scrollbar-corner-color: transparent;
        scrollbar-color: ansi_bright_black;
        scrollbar-color-hover: ansi_default;
        scrollbar-color-active: ansi_default; }
    Rooster { height: auto; }
    Footer { background: transparent; }
    """
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("left,h", "vorige", "Vorige week"),
        Binding("right,l", "volgende", "Volgende week"),
        Binding("t", "vandaag", "Vandaag"),
        Binding("n", "naar_nu", "Nu"),
        Binding("w", "weekend", "Weekend"),
        Binding("i", "vulling", "Kleurvlak"),
        Binding("r", "ververs", "Herladen"),
        Binding("question_mark,f1", "hulp", "Hulp"),
        Binding("q", "quit", "Stop"),
        Binding("up,k", "scroll(-3)", "Omhoog", show=False),
        Binding("down,j", "scroll(3)", "Omlaag", show=False),
        Binding("pageup", "pagina(-1)", "Pagina omhoog", show=False),
        Binding("pagedown,space", "pagina(1)", "Pagina omlaag", show=False),
        Binding("g,home", "begin", "Begin", show=False),
        Binding("G,end", "einde", "Einde", show=False),
    ]

    def __init__(self, pad_argument: str | None = None) -> None:
        super().__init__(ansi_color=True)
        for naam in ("ansi-dark", "textual-ansi"):  # themanaam verschilt per Textual-versie
            if naam in self.available_themes:
                self.theme = naam  # gebruik de terminalkleuren zelf
                break
        self.pad_argument = pad_argument
        self.huidig: tuple[Path, float] | None = None  # (bestand, mtime)
        self.lessen: list[Les] = []
        self.maandag = _maandag(huidige_tijd().date())
        self.weekend = False
        self.vulling = True
        self.donker = donkere_terminal()
        self.melding = ""
        self.bestandsnaam = ""
        self.nu_rij: int | None = None

    def compose(self) -> ComposeResult:
        yield Topbalk()
        yield Dagkop()
        with Scroller():
            yield Rooster()
        yield Footer()

    def on_mount(self) -> None:
        self.laad(eerste_keer=True)
        self.set_interval(3, self.controleer_bestand)  # nieuw/gewijzigd .ics? dan herladen
        self.set_interval(30, self.teken)               # klok en "nu"-lijn bijwerken

    # -- tekenen
    def teken(self) -> None:
        try:
            rooster = self.query_one(Rooster)
            topbalk = self.query_one(Topbalk)
            kop = self.query_one(Dagkop)
        except Exception:  # nog niet opgebouwd
            return
        nu = huidige_tijd()
        breedte = rooster.size.width or 120
        topbalk.update(bouw_topbalk(self.maandag, self.lessen, self.weekend, nu,
                                    topbalk.size.width or breedte, self.bestandsnaam))
        if self.melding:
            kop.update("")
            rooster.update(Text(self.melding))
            self.nu_rij = None
            return
        kop.update(bouw_kop(self.maandag, self.lessen, self.weekend, breedte, nu))
        tekst, self.nu_rij = bouw_rooster(self.maandag, self.lessen, self.weekend, breedte, nu,
                                          tijdvenster(self.lessen), self.vulling, self.donker)
        rooster.update(tekst)

    # -- bestand laden
    def laad(self, eerste_keer: bool = False) -> None:
        pad = vind_ics(self.pad_argument)
        if pad is None:
            self.lessen, self.huidig, self.bestandsnaam = [], None, ""
            self.melding = geen_bestand_melding()
            self.teken()
            return
        mtime = pad.stat().st_mtime
        try:
            lessen = parse_ics(pad.read_bytes())
        except Exception as e:  # noqa: BLE001
            self.melding = f"Kon {pad.name} niet lezen: {e}"
            self.huidig = (pad, mtime)
            self.teken()
            return
        self.melding, self.lessen, self.bestandsnaam = "", lessen, pad.name
        self.huidig = (pad, mtime)
        if eerste_keer:
            self.maandag = self._startweek(lessen)
            self.set_timer(0.2, self.naar_nu)
        self.teken()

    @staticmethod
    def _startweek(lessen: list[Les]) -> date:
        """Deze week; heeft die geen lessen, dan de eerstvolgende week met lessen."""
        deze = _maandag(huidige_tijd().date())
        if not lessen or any(_maandag(l.start.date()) == deze for l in lessen):
            return deze
        later = [l.start.date() for l in lessen if l.start.date() >= deze]
        return _maandag(min(later)) if later else _maandag(lessen[-1].start.date())

    def controleer_bestand(self) -> None:
        pad = vind_ics(self.pad_argument)
        if pad is None:
            if self.huidig is not None:
                self.laad()
            return
        if self.huidig is None or self.huidig != (pad, pad.stat().st_mtime):
            self.laad(eerste_keer=self.huidig is None or self.huidig[0] != pad)

    # -- acties
    def _scroller(self) -> Scroller:
        return self.query_one(Scroller)

    def action_vorige(self) -> None:
        self.maandag -= timedelta(days=7)
        self.teken()
        self._scroller().scroll_home(animate=False)

    def action_volgende(self) -> None:
        self.maandag += timedelta(days=7)
        self.teken()
        self._scroller().scroll_home(animate=False)

    def action_vandaag(self) -> None:
        self.maandag = _maandag(huidige_tijd().date())
        self.teken()
        self.naar_nu()

    def action_naar_nu(self) -> None:
        self.naar_nu()

    def naar_nu(self) -> None:
        if self.nu_rij is None:
            self._scroller().scroll_home(animate=False)
        else:
            self._scroller().scroll_to(y=max(self.nu_rij - 8, 0), animate=False)

    def action_weekend(self) -> None:
        self.weekend = not self.weekend
        self.teken()

    def action_vulling(self) -> None:
        self.vulling = not self.vulling
        self.teken()

    def action_ververs(self) -> None:
        self.laad()

    def action_hulp(self) -> None:
        self.push_screen(HulpScherm())

    def action_scroll(self, regels: int) -> None:
        self._scroller().scroll_relative(y=regels, animate=False)

    def action_pagina(self, richting: int) -> None:
        s = self._scroller()
        s.scroll_page_down(animate=False) if richting > 0 else s.scroll_page_up(animate=False)

    def action_begin(self) -> None:
        self._scroller().scroll_home(animate=False)

    def action_einde(self) -> None:
        self._scroller().scroll_end(animate=False)


# ------------------------------------------------------------------------ main
def main() -> None:
    args = sys.argv[1:]
    if args and args[0] in ("-h", "--help"):
        print(__doc__)
        print("Opties:\n  somtoday-tui [bestand.ics]   gebruik een specifiek bestand\n"
              "  somtoday-tui --dump          print de gelezen lessen en stop\n\n"
              "Omgeving: SOMTODAY_THEMA=licht|donker  forceer licht/donker voor de kleurvlakken")
        return
    dump = "--dump" in args
    pad_arg = next((a for a in args if not a.startswith("--")), None)

    if dump:
        pad = vind_ics(pad_arg)
        if pad is None:
            sys.exit(geen_bestand_melding())
        for l in parse_ics(pad.read_bytes()):
            print(f"{l.start:%a %d-%m %H:%M}-{l.end:%H:%M} | uur {l.uur or '-':>2} | "
                  f"{l.soort:10} | {l.titel:12} | {l.lokaal:5} | {l.docent}")
        return
    SomtodayTUI(pad_arg).run()


if __name__ == "__main__":
    main()
