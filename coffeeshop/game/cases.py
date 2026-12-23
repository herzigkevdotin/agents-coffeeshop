"""Spieldaten. Alle Personen, Firmen und Verbrechen sind erfunden. Echt sind nur die Schauplätze.

Wer es war, warum und wie, steht hier nicht: Das wird je Spiel aus einem geheimen Startwert gezogen.
Der Quelltext verrät also keine Lösung.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Place:
    name: str
    zone: str
    text: str


@dataclass(frozen=True)
class Suspect:
    name: str
    job: str
    shoe: str
    transport: str
    hand: str
    smell: str


@dataclass(frozen=True)
class Role:
    name: str
    text: str
    bonus: dict[str, int]


@dataclass(frozen=True)
class Case:
    title: str
    scene: str
    victim: str
    intro: str


PLACES = {
    "stadtplatz": Place(
        "Stadtplatz", "mitte", "Lange Fassaden, nasses Pflaster. Hinter einem Fenster brennt noch Licht."
    ),
    "bummerlhaus": Place(
        "Bummerlhaus", "mitte", "Der steile gotische Giebel wirft einen Schatten, in dem man lange stehen kann."
    ),
    "lamberg": Place(
        "Schloss Lamberg", "mitte", "Oben im Hof knirscht der Kies. Von hier hört man beide Flüsse."
    ),
    "zwischenbruecken": Place(
        "Zwischenbrücken", "mitte", "Hier treffen Enns und Steyr aufeinander. Das Wasser hat zwei Farben."
    ),
    "steyrdorf": Place("Steyrdorf", "nord", "Enge Gassen, alte Werkstätten, irgendwo läuft ein Radio."),
    "wehrgraben": Place(
        "Wehrgraben", "nord", "Kanäle, Backstein, frühere Fabriken. Das Wehr rauscht lauter als jedes Gespräch."
    ),
    "tabor": Place("Tabor", "nord", "Von hier oben sieht man, wer spät noch über die Brücken geht."),
    "christkindl": Place(
        "Christkindl", "rand", "Die Wallfahrtskirche ist zu, das Postamt auch. Im Schnee eine einzelne Spur."
    ),
    "bahnhof": Place("Bahnhof", "rand", "Der letzte Zug ist weg. Der Kaffeeautomat brummt weiter."),
}
SUSPECTS = {
    "nebelhorn": Suspect("Alma Nebelhorn", "Lotsin im Ruhestand", "klein", "Boot", "links", "Pfeifentabak"),
    "zwischenwasser": Suspect("Ferdl Zwischenwasser", "Nachtportier", "groß", "Fahrrad", "rechts", "Maschinenöl"),
    "taubenschlag": Suspect("Dr. Cordula Taubenschlag", "Restauratorin", "klein", "Auto", "rechts", "Lavendel"),
    "messingklang": Suspect("Kasimir Messingklang", "Instrumentenbauer", "groß", "Auto", "links", "Maschinenöl"),
    "wehrfeuer": Suspect("Rosa Wehrfeuer", "Glasbläserin", "klein", "Fahrrad", "links", "Weihrauch"),
    "oblate": Suspect("Balduin Oblate", "Zuckerbäcker", "groß", "Boot", "rechts", "Weihrauch"),
    "fernlicht": Suspect("Jette Fernlicht", "Taxilenkerin", "klein", "Auto", "links", "Pfeifentabak"),
    "kaltschnauz": Suspect("Theo Kaltschnauz", "Hundetrainer", "groß", "Fahrrad", "links", "Lavendel"),
}
ROLES = {
    "forensik": Role(
        "Forensik", "Liest Spuren schneller als Menschen.", {"forensics": 7, "search": 4, "observe": 2, "talk": 0}
    ),
    "reportage": Role(
        "Reportage",
        "Bekommt Antworten, wo andere Türen sehen.",
        {"talk": 7, "observe": 4, "search": 2, "forensics": 0},
    ),
    "kripo": Role(
        "Kripo",
        "Kann alles ein bisschen und nichts vergessen.",
        {"search": 5, "talk": 4, "forensics": 3, "observe": 3},
    ),
    "beschattung": Role(
        "Beschattung", "Steht im Regen und lächelt.", {"observe": 7, "search": 3, "talk": 3, "forensics": 0}
    ),
}
APPROACHES = {
    "search": "Durchsuchen",
    "forensics": "Spuren sichern",
    "talk": "Gespräche führen",
    "observe": "Beobachten",
}
METHODS = {
    "poison_before": "Gift, vor Mitternacht",
    "poison_after": "Gift, nach Mitternacht",
    "fall_before": "Stoß von der Stiege, vor Mitternacht",
    "fall_after": "Stoß von der Stiege, nach Mitternacht",
}
MOTIVES = {
    "inheritance": "Eine alte Geldsache: das Erbe",
    "blackmail": "Eine frische Geldsache: Erpressung",
    "revenge": "Eine alte Kränkung: Rache",
    "jealousy": "Eine frische Kränkung: Eifersucht",
}
CASES = {
    "nebel": Case(
        "Der Nebel am Zusammenfluss",
        "zwischenbruecken",
        "Hieronymus Pendelfluss, Uhrmacher",
        "Um 5:40 Uhr findet ein Zeitungszusteller den Uhrmacher Hieronymus Pendelfluss am Ufer, die "
        "Taschenuhr steht. Niemand will den Schrei gehört haben, aber acht Leute haben ungefragt gesagt, dass "
        "sie schliefen.",
    ),
    "spieluhr": Case(
        "Die stumme Spieluhr",
        "steyrdorf",
        "Philippa Samtkragen, Antiquitätenhändlerin",
        "Philippa Samtkragen liegt am Fuß der Ladenstiege, neben ihr eine Spieluhr, die sonst jede Stunde "
        "spielt. In dieser Nacht blieb sie still. Auf dem Tresen stehen zwei Gläser, eines davon ist "
        "frisch gespült.",
    ),
    "briefmarke": Case(
        "Post an niemanden",
        "christkindl",
        "Egon Zackenrand, Briefmarkensammler",
        "Drei Tage vor Weihnachten wird Egon Zackenrand vor dem verschlossenen Postamt gefunden. In der Hand "
        "hält er einen frankierten Umschlag ohne Adresse. Der Umschlag ist leer, die Marke gibt es "
        "offiziell nicht.",
    ),
}
# Merkmal -> Wert -> Fundtext. Diese Hinweise sind Sachbeweise und stimmen immer.
TRAIT_CLUES = {
    "shoe": {
        "klein": "Schuhabdruck im feuchten Kies, höchstens Größe 39.",
        "groß": "Schuhabdruck im feuchten Kies, mindestens Größe 44.",
    },
    "transport": {
        "Boot": "Nasses Tauwerk und ein frischer Kratzer am Anleger.",
        "Fahrrad": "Schmale Reifenspur, daneben ein Rest Kettenfett.",
        "Auto": "Ein Parkschein, gezogen um 23:12 Uhr und nie bezahlt.",
    },
    "hand": {
        "links": "Der Knoten am Schal des Opfers ist seitenverkehrt. Das war jemand mit links.",
        "rechts": "Der Griffabdruck am Geländer stammt von einer rechten Hand.",
    },
    "smell": {
        "Pfeifentabak": "Am Mantel des Opfers hängt der Geruch von Pfeifentabak. Das Opfer rauchte nicht.",
        "Maschinenöl": "Ein Fleck Maschinenöl auf dem Ärmel des Opfers.",
        "Lavendel": "Ein Taschentuch mit Lavendelduft, ohne Monogramm.",
        "Weihrauch": "Am Kragen des Opfers feine Reste von Weihrauch.",
    },
}
METHOD_CLUES = {
    "poison": "Im Glas findet das Labor Spuren, die in keinen Kaffee gehören.",
    "fall": "Die Prellungen passen zu einem Sturz über viele Stufen. Im Blut ist nichts Auffälliges.",
    "before": "Die Uhr des Opfers blieb um 23:31 Uhr stehen, und sie ging genau.",
    "after": "Um 0:20 Uhr schickte das Opfer noch eine Nachricht. Sie endet mitten im Satz.",
}
MOTIVE_CLUES = {
    "money": "Kontoauszüge mit rot eingekreisten Summen. Es ging um Geld.",
    "feeling": "Ein zerrissenes Foto, sorgfältig wieder zusammengeklebt. Um Geld ging es hier nicht.",
    "old": "Der älteste Brief im Bündel ist zwanzig Jahre alt. Die Sache begann lange vor dieser Nacht.",
    "new": "Alle Nachrichten sind aus den letzten zwei Wochen. Davor kannten sich die beiden kaum.",
}
RANKS = ((0, "Aushilfe"), (100, "Spürnase"), (300, "Ermittlung"), (700, "Nachtschichtleitung"), (1500, "Legende"))
