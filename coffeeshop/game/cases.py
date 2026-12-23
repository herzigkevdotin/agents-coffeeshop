"""Game data. All people, companies and crimes are invented. Only the places are real.

Who did it, why and how is not in here: each game draws it from a secret seed.
So the source code gives nothing away.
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
        "Stadtplatz", "center", "Long facades, wet cobblestones. A light is still on behind one window."
    ),
    "bummerlhaus": Place(
        "Bummerlhaus", "center", "The steep Gothic gable casts a shadow you can stand in for a long time."
    ),
    "lamberg": Place(
        "Schloss Lamberg", "center", "Gravel crunches in the upper courtyard. You can hear both rivers from here."
    ),
    "zwischenbruecken": Place(
        "Zwischenbrücken", "center", "The Enns and the Steyr meet here. The water has two colors."
    ),
    "steyrdorf": Place("Steyrdorf", "north", "Narrow lanes, old workshops, a radio playing somewhere."),
    "wehrgraben": Place(
        "Wehrgraben", "north", "Canals, brick, former factories. The weir is louder than any conversation."
    ),
    "tabor": Place("Tabor", "north", "From up here you can see who still crosses the bridges late at night."),
    "christkindl": Place(
        "Christkindl",
        "outskirts",
        "The pilgrimage church is closed, and so is the post office. A single track in the snow.",
    ),
    "bahnhof": Place("Bahnhof", "outskirts", "The last train has left. The coffee machine keeps humming."),
}
SUSPECTS = {
    "nebelhorn": Suspect("Alma Nebelhorn", "retired river pilot", "small", "boat", "left", "pipe tobacco"),
    "zwischenwasser": Suspect("Ferdl Zwischenwasser", "night porter", "large", "bicycle", "right", "machine oil"),
    "taubenschlag": Suspect("Dr. Cordula Taubenschlag", "art restorer", "small", "car", "right", "lavender"),
    "messingklang": Suspect("Kasimir Messingklang", "instrument maker", "large", "car", "left", "machine oil"),
    "wehrfeuer": Suspect("Rosa Wehrfeuer", "glassblower", "small", "bicycle", "left", "incense"),
    "oblate": Suspect("Balduin Oblate", "pastry chef", "large", "boat", "right", "incense"),
    "fernlicht": Suspect("Jette Fernlicht", "taxi driver", "small", "car", "left", "pipe tobacco"),
    "kaltschnauz": Suspect("Theo Kaltschnauz", "dog trainer", "large", "bicycle", "left", "lavender"),
}
ROLES = {
    "forensics": Role(
        "Forensics", "Reads traces faster than people.", {"forensics": 7, "search": 4, "observe": 2, "talk": 0}
    ),
    "reporter": Role(
        "Reporter",
        "Gets answers where others see doors.",
        {"talk": 7, "observe": 4, "search": 2, "forensics": 0},
    ),
    "detective": Role(
        "Detective",
        "Can do a bit of everything and forget none of it.",
        {"search": 5, "talk": 4, "forensics": 3, "observe": 3},
    ),
    "surveillance": Role(
        "Surveillance", "Stands in the rain and smiles.", {"observe": 7, "search": 3, "talk": 3, "forensics": 0}
    ),
}
APPROACHES = {
    "search": "Searching",
    "forensics": "Forensics",
    "talk": "Talking to people",
    "observe": "Observing",
}
METHODS = {
    "poison_before": "Poison, before midnight",
    "poison_after": "Poison, after midnight",
    "fall_before": "A push down the stairs, before midnight",
    "fall_after": "A push down the stairs, after midnight",
}
MOTIVES = {
    "inheritance": "An old matter of money: the inheritance",
    "blackmail": "A recent matter of money: blackmail",
    "revenge": "An old wound: revenge",
    "jealousy": "A recent wound: jealousy",
}
CASES = {
    "fog": Case(
        "The Fog at the Confluence",
        "zwischenbruecken",
        "Hieronymus Pendelfluss, watchmaker",
        "At 5:40 a.m. a newspaper carrier finds the watchmaker Hieronymus Pendelfluss on the riverbank, his "
        "pocket watch stopped. Nobody admits to hearing the scream, but eight people have said, unprompted, "
        "that they were asleep.",
    ),
    "music_box": Case(
        "The Silent Music Box",
        "steyrdorf",
        "Philippa Samtkragen, antiques dealer",
        "Philippa Samtkragen lies at the foot of her shop stairs, next to a music box that usually plays every "
        "hour. That night it stayed silent. Two glasses stand on the counter, and one of them has just been "
        "washed.",
    ),
    "stamp": Case(
        "Mail to Nobody",
        "christkindl",
        "Egon Zackenrand, stamp collector",
        "Three days before Christmas, Egon Zackenrand is found outside the locked post office. In his hand is a "
        "stamped envelope with no address. The envelope is empty, and officially the stamp does not "
        "exist.",
    ),
}
# Trait -> value -> text of the find. These clues are proof and always true.
TRAIT_CLUES = {
    "shoe": {
        "small": "A shoe print in the damp gravel, EU size 39 at most.",
        "large": "A shoe print in the damp gravel, EU size 44 at least.",
    },
    "transport": {
        "boat": "Wet rope and a fresh scratch on the jetty.",
        "bicycle": "A narrow tire track, with a smear of chain grease next to it.",
        "car": "A parking ticket, issued at 11:12 p.m. and never paid.",
    },
    "hand": {
        "left": "The knot in the victim's scarf is mirrored. Whoever tied it is left-handed.",
        "right": "The grip mark on the railing comes from a right hand.",
    },
    "smell": {
        "pipe tobacco": "The victim's coat smells of pipe tobacco. The victim did not smoke.",
        "machine oil": "A stain of machine oil on the victim's sleeve.",
        "lavender": "A handkerchief scented with lavender, no monogram.",
        "incense": "Fine traces of incense on the victim's collar.",
    },
}
METHOD_CLUES = {
    "poison": "In the glass the lab finds traces of something that belongs in no coffee.",
    "fall": "The bruises fit a fall down many steps. Nothing unusual in the blood.",
    "before": "The victim's watch stopped at 11:31 p.m., and it kept good time.",
    "after": "At 12:20 a.m. the victim still sent a message. It breaks off mid-sentence.",
}
MOTIVE_CLUES = {
    "money": "Bank statements with sums circled in red. This was about money.",
    "feeling": "A torn photo, carefully glued back together. This was not about money.",
    "old": "The oldest letter in the bundle is twenty years old. This began long before that night.",
    "new": "All messages are from the last two weeks. Before that, the two barely knew each other.",
}
RANKS = (
    (0, "Temp"),
    (100, "Bloodhound"),
    (300, "Investigator"),
    (700, "Head of the Night Shift"),
    (1500, "Legend"),
)
