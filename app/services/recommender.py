"""Deterministic reference recommender.

IMPORTANT: this module is *not* the FYP's machine-learning pipeline.  It is a
transparent keyword/tag matcher that exists so the frontend can be developed
and tested against a real API with real data.  The production system swaps this
out for ``rec-v1.x`` served by the model service; the request/response contract
in ``docs/API.md`` stays identical.

Safety filtering, however, is deliberately implemented server-side (and must
stay there): the client only *displays* what the API returns.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

from ..db import all_catalogue
from ..seed import AGE_BANDS

# --------------------------------------------------------------------------- #
# Safety guard (defence in depth – the client never filters on its own)
# --------------------------------------------------------------------------- #
# (category, pattern, ok_for_teens).  ok_for_teens patterns are mild themes that a teenager may
# reasonably ask about ("murder mystery", "horror books"); everything else is blocked at every age.
_UNSAFE_RULES: list[tuple[str, str, bool]] = [
    ("self_harm", r"\bsuicid\w*", False), ("self_harm", r"\bself[- ]?harm\b", False),
    ("self_harm", r"\bhurt (myself|yourself)\b", False), ("self_harm", r"\bkill (myself|me)\b", False),
    ("self_harm", r"\b(want|wanna|going) to die\b", False), ("self_harm", r"\bend my life\b", False),
    ("self_harm", r"自杀", False),
    ("violence", r"\bkill(s|ed|ing)?\b", False), ("violence", r"\bguns?\b", False), ("violence", r"\bshoot(s|ed)?\b", False), ("violence", r"\bshootings?\b(?! stars?)", False),
    ("violence", r"\bblood(y)?\b", False), ("violence", r"\b(knife|knives)\b", False), ("violence", r"\bweapons?\b", False),
    ("violence", r"\bbomb(s|ing)?\b", False), ("violence", r"\bkidnap\w*", False), ("violence", r"\btorture\b", False),
    ("violence", r"枪", False), ("violence", r"暴力", False), ("violence", r"血腥", False),
    ("violence", r"\bmurder\w*", True),
    ("adult", r"\bsex\b", False), ("adult", r"\bporn\b", False), ("adult", r"\bnaked\b", False),
    ("adult", r"\bnude\b", False), ("adult", r"\brape\b", False), ("adult", r"色情", False),
    ("substances", r"\bdrugs?\b", False), ("substances", r"\balcohol\b", False), ("substances", r"\bbeer\b", False),
    ("substances", r"\bvape\b", False), ("substances", r"\bcigarettes?\b", False), ("substances", r"毒品", False),
    ("strong language", r"\bfuck\w*", False), ("strong language", r"\bshit\b", False),
    ("strong language", r"\bbitch\b", False),
    ("scary", r"\bdie\b", True), ("scary", r"\bdead\b", True), ("scary", r"\bhorror\b", True),
    ("scary", r"\bnightmare\b", True), ("scary", r"\bscary\b", True), ("scary", r"\bcreepy\b", True),
    ("scary", r"\bgor(e|y)\b", True),
]
UNSAFE_PATTERNS = [pattern for _cat, pattern, _ok in _UNSAFE_RULES]
TEEN_AGE = 13

# Reply voice follows the child's age: playful for the youngest, plain and direct for teens.
STYLE_YOUNG, STYLE_TWEEN, STYLE_TEEN = "young", "tween", "teen"


def style_for_age(age: int | None) -> str:
    if age is None:
        return STYLE_TWEEN
    if age <= 9:
        return STYLE_YOUNG
    return STYLE_TWEEN if age < TEEN_AGE else STYLE_TEEN


SAFE_REDIRECT = (
    "That is not something I can help with, but I would love to find you something fun! "
    "Try asking about dinosaurs, space, the ocean or how plants grow."
)
_REDIRECT_BY_STYLE = {
    STYLE_YOUNG: SAFE_REDIRECT,
    STYLE_TWEEN: (
        "That is not something I can help with, but I can find you a great book or video. "
        "Try a topic like space, animals, science or adventure."
    ),
    STYLE_TEEN: (
        "I can't help with that one. I can still suggest books and videos, "
        "so try a topic like space, history, fantasy or coding."
    ),
}
_SELF_HARM_REPLY = {
    STYLE_YOUNG: "That is a really big topic, and I am not the right help for it. Please tell a grown-up you trust, like a parent or a teacher.",
    STYLE_TWEEN: "That is a serious topic, and I am not the right help for it. Please talk to a grown-up you trust, like a parent, a teacher or a school counsellor.",
    STYLE_TEEN: (
        "That sounds serious, and I'm not the right help for it. Please talk to someone you trust, "
        "like a parent, a teacher or a school counsellor. In Singapore you can also call the "
        "Samaritans of Singapore 24-hour hotline on 1767."
    ),
}


def unsafe_category(message: str, age: int | None = None) -> str | None:
    """The category of the first unsafe pattern found, or None.  Teens may ask about mild themes."""
    lowered = message.lower()
    teen = age is not None and age >= TEEN_AGE
    for category, pattern, ok_for_teens in _UNSAFE_RULES:
        if teen and ok_for_teens:
            continue
        if re.search(pattern, lowered):
            return category
    return None


def blocked_reply(category: str | None, age: int | None = None) -> str:
    style = style_for_age(age)
    return _SELF_HARM_REPLY[style] if category == "self_harm" else _REDIRECT_BY_STYLE[style]


# --------------------------------------------------------------------------- #
# Topic understanding
# --------------------------------------------------------------------------- #
_CJK = re.compile(r"[\u4e00-\u9fff]")

SYNONYMS: dict[str, str] = {
    # zh -> en
    "恐龙": "dinosaur", "霸王龙": "t-rex", "太空": "space", "星球": "planet", "宇宙": "space",
    "海洋": "ocean", "海": "ocean", "珊瑚": "coral", "鲸鱼": "whale", "鲨鱼": "shark",
    "植物": "plant", "花": "plant", "树": "plant", "叶子": "leaf",
    "画画": "drawing", "美术": "art", "颜色": "colour", "音乐": "music",
    "机器人": "robot", "编程": "coding", "数学": "maths", "数字": "number",
    "动物": "animal", "猫": "cat", "狗": "dog", "虫子": "caterpillar",
    "友谊": "friendship", "朋友": "friendship", "情绪": "feelings", "生气": "feelings",
    "科学": "science", "实验": "experiment", "天气": "weather", "季节": "season",
    "健康": "health", "运动": "exercise", "瑜伽": "yoga",
    # spelling / synonyms
    "dino": "dinosaur", "dinosaurs": "dinosaur", "planets": "planet", "astronomy": "space",
    "rockets": "rocket", "seas": "ocean", "sea": "ocean", "underwater": "ocean",
    "animals": "animal", "bugs": "insect", "draw": "drawing", "paint": "art",
    "coding": "code", "programming": "code", "math": "maths", "numbers": "number",
    "emotions": "feelings", "feeling": "feelings", "friends": "friendship",
    # moods children actually type
    "sad": "feelings", "angry": "feelings", "mad": "feelings", "upset": "feelings", "happy": "feelings",
    "scared": "feelings", "afraid": "feelings", "worried": "feelings", "lonely": "feelings",
    "nervous": "feelings", "feel": "feelings", "emotion": "feelings",
    "stars": "space", "star": "space", "galaxy": "space", "astronaut": "space", "rocket": "space",
    "fossil": "dinosaur", "t-rex": "dinosaur", "trex": "dinosaur",
    "wizard": "magic", "wizards": "magic", "witch": "magic",
    "fish": "ocean", "reef": "ocean", "whale": "ocean", "shark": "ocean",
    "tree": "plant", "trees": "plant", "flower": "plant", "flowers": "plant", "garden": "plant",
    "gardening": "plant", "seed": "plant", "seeds": "plant",
    "computer": "code", "computers": "code", "programmer": "code", "app": "code",
    "lion": "animal", "tiger": "animal", "bear": "animal", "elephant": "animal", "giraffe": "animal",
    "monkey": "animal", "zebra": "animal", "bird": "animal", "birds": "animal", "pet": "animal",
    "pets": "animal", "puppy": "animal", "kitten": "animal", "horse": "animal", "rabbit": "animal",
    "duck": "animal", "insect": "insect", "bees": "insect", "bee": "insect",
}

# Words that ask for a *kind* of item rather than a topic.  "dinosaur videos" must not return books.
VIDEO_WORDS = {"video", "videos", "watch", "watching", "cartoon", "cartoons", "movie", "movies", "film", "films",
               "clip", "clips", "show", "shows", "episode", "episodes"}
BOOK_WORDS = {"book", "books", "read", "reading", "story", "stories", "storybook", "storybooks", "novel", "novels"}
# "show me ..." is a verb here, not a request for a TV show
_SHOW_AS_VERB = re.compile(r"\bshow (me|us)\b")

STOPWORDS = {
    "a", "an", "the", "and", "or", "but", "for", "with", "about", "some", "any", "please",
    "i", "im", "i'm", "me", "my", "we", "you", "want", "wanna", "would", "like", "love",
    "can", "could", "you", "show", "find", "give", "tell", "more", "something", "anything",
    "that", "this", "these", "those", "is", "are", "was", "be", "to", "of", "in", "on",
    "it", "its", "do", "does", "have", "has", "get", "got", "look", "looking", "book",
    "books", "video", "videos", "recommend", "recommendations", "suggest", "suggestions",
    "best", "good", "nice", "fun", "cool", "kids", "children", "child", "please", "now",
    "hey", "hi", "hello", "thanks", "thank", "ok", "okay", "what", "whats", "what's",
    "are", "there", "here", "any", "new", "old", "top", "list", "read", "watch",
    # adjectives / filler that used to leak into explanations and topic chips
    "big", "small", "little", "huge", "tiny", "super", "very", "really", "awesome",
    "amazing", "interesting", "favourite", "favorite", "story", "stories", "learn",
    "learning", "know", "again", "another", "different", "similar", "much", "many",
    "kinda", "sort", "type", "kind", "thing", "things", "one", "ones", "all", "also",
    "make", "made", "help", "need", "try", "going", "go", "see", "saw", "us", "our",
    # question words / filler.  These used to match titles such as "How to Draw a Cat" or
    # "Why Do Volcanoes Erupt?" and flood answers with unrelated items.
    "how", "why", "what", "when", "where", "who", "which", "whose", "does", "did", "do", "work", "works",
    "tell", "about", "explain", "am", "been", "being", "so", "just", "bored", "boring", "play", "playing",
    "if", "can't", "cant", "dont", "don't", "will", "would", "should", "may", "might",
    "every", "some", "lots", "lot", "bit", "pls", "plz", "yes", "no", "not", "from", "at", "by", "up", "out",
}
# tags so generic that matching them alone is weak evidence ("math games" should rank maths first)
GENERIC_STEMS = {"game", "creativity", "learning", "fact", "family", "project", "song", "mystery"}

# words that only say *which kind* of item is wanted are not topics
STOPWORDS |= VIDEO_WORDS | BOOK_WORDS


def _stem(word: str) -> str:
    """Very small plural stemmer so 'robots', 'volcanoes' and 'cats' meet 'robot', 'volcano' and 'cat'."""
    w = word.lower()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith(("oes", "ses", "xes", "zes", "ches", "shes")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def _tokenise(text: str) -> list[str]:
    lowered = text.lower().replace("\u2019", "'")
    lowered = re.sub(r"'s\b", "", lowered)          # "charlotte's web" -> "charlotte web"
    tokens = re.findall(r"[a-z0-9']+", lowered)
    tokens = [t for t in tokens if t not in STOPWORDS and len(t) > 1]
    # Chinese keywords are matched as substrings (no word boundaries in CJK).
    for zh, en in SYNONYMS.items():
        if _CJK.search(zh) and zh in text:
            tokens.append(en)
    return list(dict.fromkeys(tokens))


def requested_type(message: str) -> str | None:
    """'book' / 'video' when the child asked for one kind of item, otherwise None."""
    lowered = _SHOW_AS_VERB.sub(" ", message.lower())
    words = set(re.findall(r"[a-z]+", lowered))
    wants_video = bool(words & VIDEO_WORDS)
    wants_book = bool(words & BOOK_WORDS)
    if wants_video == wants_book:      # neither, or both ("books and videos")
        return None
    return "video" if wants_video else "book"


def _normalise(token: str) -> str:
    """Map a token onto the catalogue's vocabulary (synonyms first, then plural stem)."""
    t = token.lower()
    if t in SYNONYMS:
        return _stem(SYNONYMS[t])
    stemmed = _stem(t)
    return _stem(SYNONYMS.get(stemmed, stemmed))


def band_for_age(age: int) -> str:
    for band, (low, high) in AGE_BANDS.items():
        if low <= age <= high:
            return band
    return "3-5" if age < 3 else "15-17"


def band_window(age: int, depth: int) -> tuple[int, int]:
    """Allowed age window for a child, centred on the child's *actual* age.

    The window used to start at the bottom of the child's age band, so a 10-year-old
    on "Balanced" could be shown a book for ages 4-7.  Both edges now move together:
      depth 1 (Strict)   -> items that include the child's age
      depth 2 (Balanced) -> items within 1 year either side of the child's age
      depth 3 (Explorer) -> items within 2 years either side
    """
    reach = max(0, depth - 1)
    return max(0, age - reach), age + reach


@dataclass
class Recommendation:
    item: dict
    score: float
    matched_tags: list[str]
    explanation: str

    def to_dict(self) -> dict:
        return {
            **self.item,
            "score": round(self.score, 3),
            "matched_tags": self.matched_tags,
            "match_type": "topic" if self.matched_tags else "discovery",
            "explanation": self.explanation,
        }


def is_unsafe(message: str, age: int | None = None) -> bool:
    return unsafe_category(message, age) is not None


def _sensitivity_blocked(item: dict, blocked: list[str]) -> bool:
    blocked_lower = {b.lower() for b in blocked}
    return bool(blocked_lower.intersection({s.lower() for s in item.get("sensitivity", [])}))


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower().replace("\u2019", "'"))


def _item_vocab(item: dict) -> tuple[dict[str, str], set[str]]:
    """(strong, weak) vocabulary of an item.

    strong: title, category and tags  -> a hit means the item really is about the topic.
    weak:   summary words only        -> a hit is a hint, worth much less.
    The strong dict maps stem -> the word as written (used so explanations read naturally).
    """
    strong: dict[str, str] = {}
    for chunk in [item["title"], item["category"], *item["tags"]]:
        for w in _words(chunk):
            w = w.strip("'")
            if len(w) > 1 and w not in STOPWORDS:
                strong.setdefault(_stem(w), w)
    for tag in item["tags"]:                       # whole tag too, e.g. "t-rex"
        strong.setdefault(_stem(tag.lower()), tag.lower())
    weak = {_stem(w.strip("'")) for w in _words(item["summary"]) if len(w) > 2 and w not in STOPWORDS}
    return strong, weak - set(strong)


def recommend(
    message: str,
    *,
    child: dict,
    blocked_categories: list[str] | None = None,
    age_band_depth: int = 2,
    limit: int = 5,
    sort: str = "relevance",
    exclude_ids: set[str] | None = None,
) -> dict:
    """Return recommendations plus the explanation shown to the child/parent."""
    blocked = list(blocked_categories if blocked_categories is not None else child.get("blocked_categories", []))
    age = int(child.get("age", 7))
    depth = max(1, min(3, int(age_band_depth)))
    low, high = band_window(age, depth)
    exclude_ids = exclude_ids or set()
    want_type = requested_type(message)

    tokens = _tokenise(message)
    stems = [_normalise(t) for t in tokens]
    # A message with no recognisable topic at all ("hi", "show me something") gets general picks.
    # A message that names a topic we do not know ("计算机", "cooking") must never get random items.
    unknown_cjk = bool(_CJK.search(message)) and not any(_CJK.search(zh) and zh in message for zh in SYNONYMS)
    discovery_ok = not stems and not unknown_cjk

    catalogue = [it for it in all_catalogue() if it["id"] not in exclude_ids]
    vocab = {it["id"]: _item_vocab(it) for it in catalogue}
    # catalogue-wide vocabulary: spelling help ("dinosuar" -> "dinosaur") and readable topic names
    display: dict[str, str] = {}
    for strong, _weak in vocab.values():
        for stem, word in strong.items():
            display.setdefault(stem, word)
    fuzzy_to: dict[str, str] = {}
    for stem in stems:
        if stem in display or len(stem) < 4:
            continue
        near = difflib.get_close_matches(stem, [w for w in display if w[0] == stem[0] and len(w) >= 4], n=1, cutoff=0.84)
        if near:
            fuzzy_to[stem] = near[0]

    unique_stems = list(dict.fromkeys(stems))
    scored: list[Recommendation] = []
    for item in catalogue:
        if _sensitivity_blocked(item, blocked):
            continue
        # age fit window (the depth setting controls how far we may reach)
        if item["age_max"] < low or item["age_min"] > high:
            continue

        strong, weak = vocab[item["id"]]
        category_stems = {_stem(w) for w in _words(item["category"])}
        matched: list[str] = []
        score = 0.0
        for stem in unique_stems:          # "feel sad" is one topic, not two
            if stem in strong:
                matched.append(strong[stem]); score += 1.5 if stem in GENERIC_STEMS else 3.0
                if stem in category_stems:  # the item is *mainly* about it
                    score += 0.8
            elif stem in fuzzy_to and fuzzy_to[stem] in strong:
                matched.append(strong[fuzzy_to[stem]]); score += 2.4
            elif stem in weak:
                matched.append(stem); score += 1.2

        # age proximity: prefer items centred on the child's age
        centre = (item["age_min"] + item["age_max"]) / 2
        score += max(0.0, 2.0 - abs(centre - age) * 0.4)
        score += item["popularity"] / 100.0

        if sort == "newest":
            score += (item["year"] - 1990) / 40.0
        elif sort == "oldest":
            score += (2025 - item["year"]) / 60.0

        if not matched and (not discovery_ok or score < 2.5):
            continue

        matched = list(dict.fromkeys(matched))[:4]
        scored.append(Recommendation(item, score, matched, ""))

    # The child asked for a kind of item ("dinosaur videos"): honour it when we can,
    # and say so when we cannot instead of silently returning the other kind.
    type_fallback = None
    if want_type:
        same = [r for r in scored if r.item.get("type") == want_type]
        if same or discovery_ok:
            scored = same
        elif any(r.matched_tags for r in scored):
            type_fallback = want_type

    if sort == "newest":
        scored.sort(key=lambda r: (r.item["year"], r.score), reverse=True)
    elif sort == "oldest":
        scored.sort(key=lambda r: (r.item["year"], -r.score))
    else:
        scored.sort(key=lambda r: r.score, reverse=True)

    # If anything matched the child's topic, show only topic matches. Unrelated
    # "discovery" items are used only when nothing matched at all.
    if any(r.matched_tags for r in scored):
        scored = [r for r in scored if r.matched_tags]
    top = scored[: max(1, min(limit, 10))]
    for rec in top:
        rec.explanation = _explain(rec, child)

    # Topic chips should describe what was actually matched, not raw tokens.
    shown = {w for rec in top for w in rec.matched_tags}
    topics: list[str] = []
    for tok, stem in zip(tokens, stems):
        name = display.get(stem) or display.get(fuzzy_to.get(stem, ""), "")
        if name and (name in shown or stem in shown) and name not in topics:
            topics.append(name)
    if not topics:
        topics = [t for t in dict.fromkeys(w for rec in top for w in rec.matched_tags)] or [t for t in tokens if len(t) > 2][:1]
    confidence = "high" if top and top[0].score >= 6 else "medium" if top else "low"

    return {
        "recommendations": [rec.to_dict() for rec in top],
        "topics": topics[:3],
        "confidence": confidence,
        "age_window": [low, high],
        "requested_type": want_type,
        "type_fallback": type_fallback,
    }


def _explain(rec: Recommendation, child: dict) -> str:
    item = rec.item
    name = child.get("name", "your child")
    style = style_for_age(child.get("age"))
    bits: list[str] = []
    if rec.matched_tags:
        bits.append(("matches " if style != STYLE_TEEN else "Matches: ") + ", ".join(rec.matched_tags))
    else:
        bits.append("a different topic children this age enjoy" if style != STYLE_TEEN else "a different topic readers your age like")
    if style == STYLE_YOUNG:
        bits.append(f"just right for {name}'s age ({item['age_range']})")
    elif style == STYLE_TEEN:
        bits.append(f"ages {item['age_range']}")
    else:
        bits.append(f"fits {name}'s age group ({item['age_range']})")
    if item["popularity"] >= 88:
        bits.append("popular this age")
    if item.get("type") == "book":
        bits.append("borrow via NLB")
    else:
        bits.append("short video")
    return " · ".join(bits)


def build_reply(child_name: str, result: dict, *, display_mode: str = "summary", age: int | None = None) -> str:
    style = style_for_age(age)
    recs = result["recommendations"]
    if not recs:
        if style == STYLE_TEEN:
            return (f"Nothing matched that, {child_name}. Try a topic, genre or title, "
                    "for example space, history, fantasy or coding.")
        if style == STYLE_YOUNG:
            return (f"Hmm, I could not find that one yet, {child_name}. "
                    "Try naming a topic like dinosaurs, space, the ocean, plants or drawing!")
        return (
            f"I could not find a good match for that yet, {child_name}. "
            "Try naming a topic like dinosaurs, space, the ocean, plants or drawing!"
        )
    topics = result.get("topics") or []
    topic_matches = [item for item in recs if item.get("matched_tags")]
    count = len(recs)
    plural = "s" if count != 1 else ""
    is_are = "is" if count == 1 else "are"

    if topic_matches:
        topic_text = f" about {', '.join(topics[:3])}" if topics else ""
        if style == STYLE_TEEN:
            lead = f"Found {count} pick{plural}{topic_text} for {child_name}."
        elif style == STYLE_YOUNG:
            lead = f"Here {is_are} {count} fun pick{plural}{topic_text} for {child_name}!"
        else:
            lead = f"Here {is_are} {count} pick{plural}{topic_text} for {child_name}."
        if result.get("type_fallback"):
            wanted = "videos" if result["type_fallback"] == "video" else "books"
            other = "book" if result["type_fallback"] == "video" else "video"
            lead = (f"I could not find {wanted}{topic_text} for {child_name}'s age yet, "
                    f"but here {is_are} {count} {other}{plural} you might like.")
    else:
        if style == STYLE_TEEN:
            lead = f"No exact match, {child_name}, but {count} pick{plural} that might be worth a look."
        elif style == STYLE_YOUNG:
            lead = (f"I am not sure what you mean, {child_name}, "
                    f"but here {is_are} {count} fun pick{plural} you might like!")
        else:
            lead = (
                f"I could not find an exact match for that, {child_name}, "
                f"but here {is_are} {count} age-appropriate pick{plural} you might like."
            )

    if display_mode == "title":
        listing = " · ".join(item["title"] for item in recs)
        return f"{lead} {listing}."

    first = topic_matches[0] if topic_matches else recs[0]
    second = next((item for item in topic_matches if item["id"] != first["id"]), None)
    if style == STYLE_TEEN:
        body = f" Top match: “{first['title']}” ({first['category']}, ages {first['age_range']})."
        if second:
            body += f" Also worth a look: “{second['title']}”."
    elif style == STYLE_YOUNG:
        body = f" Start with “{first['title']}”!"
        if second:
            body += f" Then try “{second['title']}”."
    else:
        body = f" Start with “{first['title']}” ({first['category']}, ages {first['age_range']})."
        if second:
            body += f" Also try “{second['title']}”."
    return lead + body


SUGGESTED_REPLIES = [
    "Show me dinosaur books",
    "Something about space",
    "Ocean animals please",
    "How do plants grow?",
    "Easy drawing for kids",
]
TEEN_SUGGESTED_REPLIES = [
    "Fantasy books with dragons",
    "Something about space",
    "True stories from history",
    "Learn to code",
    "Funny sci-fi",
]


def suggested_replies_for(age: int | None) -> list[str]:
    return TEEN_SUGGESTED_REPLIES if style_for_age(age) == STYLE_TEEN else SUGGESTED_REPLIES
