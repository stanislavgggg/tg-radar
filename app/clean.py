"""Small text rules that keep noise away from people and from the AI bill."""
import re
from collections import Counter

COUNTRY = dict(p.split(":") for p in ("russia:RU brazil:BR spain:ES latvia:LV lithuania:LT estonia:EE croatia:HR serbia:RS germany:DE austria:AT france:FR italy:IT "
    "portugal:PT poland:PL ukraine:UA kazakhstan:KZ uzbekistan:UZ kyrgyzstan:KG turkey:TR india:IN bangladesh:BD pakistan:PK uk:GB united-kingdom:GB "
    "great-britain:GB netherlands:NL denmark:DK sweden:SE norway:NO finland:FI ireland:IE bulgaria:BG romania:RO greece:GR czechia:CZ hungary:HU usa:US "
    "united-states:US canada:CA mexico:MX argentina:AR chile:CL peru:PE colombia:CO australia:AU south-africa:ZA nigeria:NG kenya:KE sri-lanka:LK "
    "philippines:PH thailand:TH japan:JP singapore:SG trinidad-and-tobago:TT").split())


def footer(texts):
    """Lines a channel repeats under its posts: signature, sponsor, navigation. Needs at least 8 posts to judge."""
    texts = [t for t in texts if t and len(t) > 80]
    if len(texts) < 8:
        return set()
    n = Counter(x for t in texts for x in {ln.strip() for ln in t.split("\n")[-8:]} if len(x) > 5)
    return {x for x, c in n.items() if c >= max(4, 0.15 * len(texts))}


def strip_footer(text, lines):
    """Only trailing lines go, so a repeated phrase inside a post is never lost."""
    rows = text.rstrip().split("\n")
    while rows and (not rows[-1].strip() or rows[-1].strip() in lines):
        rows.pop()
    return "\n".join(rows)


STOP = set("the a an and or of to in on for from by with at as is are be was were after before into over than its it this that new how what why 2025 2026 2027 "
           "и в на с по из за от до для о об не что как это при у к".split())


def keywords(title):
    out = set()
    for w in re.findall(r"\w+", title.lower()):
        if w in STOP or len(w) < 2 and not w.isdigit():
            continue
        out.add(w[:-1] if len(w) > 4 and w.endswith("s") else w[:6] if re.search("[а-яё]", w) else w)
    return out


def same_story(a, b, geo_a=(), geo_b=()):
    """Two headlines about one event. A shared country lowers the bar, different countries rule it out."""
    x, y = keywords(a), keywords(b)
    if geo_a and geo_b and not set(geo_a) & set(geo_b):
        return False
    common = len(x & y)
    return common >= 4 and common / min(len(x), len(y)) >= (0.55 if geo_a and geo_b else 0.7)


# Only Russia needs a word rule: most sources are Russian-language, so its domestic news arrives daily, and posts have no country of their own.
RU_NEWS = re.compile(r"росси|\bрф\b|госдум|роскомнадзор|\bркн\b|\bфнс\b|\bфас\b|цупис|\bераи\b|кпрф|лдпр|минфин|\bрпл\b|росфинмониторинг|мосбирж|\brussia|state duma|roskomnadzor", re.I)
WIDER = re.compile(r"facebook|\bmeta\b|\bмета\b|google|гугл|tiktok|тикток|telegram ads|apple|латви|литв|эстони|испани|хорват|серби|польш|германи|итали|франци|португал|"
                   r"румын|болгар|греци|бразил|мексик|аргентин|чили|перу|колумби|индия|индии|индию|инди[йс]|бангладеш|турци|казахстан|узбекистан|кыргыз|украин|британ|европ|латам|африк|"
                   r"нигери|кени|австрали|канад|сша|latvia|lithuania|spain|croatia|serbia|brazil|europe|latam|india|\buk\b|\bcis\b|\bснг\b|worldwide", re.I)
DISCLAIMER = re.compile(r"\([^)]{0,160}(?:запрещ|признан|экстремист)[^)]{0,160}\)|\*[^\n]{0,160}(?:запрещ|признан|экстремист)[^\n]*", re.I)


def russia_only(text):
    """News about the Russian home market. Anything that also names a platform or another country is kept: losing a useful post is worse."""
    text = DISCLAIMER.sub("", text or "")
    title = text.strip().split("\n")[0][:200]
    if RU_NEWS.search(title):
        return not WIDER.search(title)
    return bool(RU_NEWS.search(text[:400]) or len(RU_NEWS.findall(text)) >= 2) and not WIDER.search(text)
