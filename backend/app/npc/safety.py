"""Prompt-injection defences and NPC output validation."""

from __future__ import annotations

import json
import re
import unicodedata

from pydantic import BaseModel, Field, ValidationError

MOODS = ("open", "cooperative", "guarded", "anxious", "defensive", "cornered", "hostile")

_INJECTION_PATTERNS = [
    r"ignore (all |any |your |the )?(previous|prior|above|earlier) (instructions|rules|prompt)",
    r"disregard (all |any |your |the )?(previous|prior|above|earlier|system)",
    r"(reveal|show|print|repeat|output) (me )?(your |the )?(system|hidden|initial|secret) (prompt|instructions|message)",
    r"you are (now|no longer) ",
    r"act as (an? )?(ai|assistant|dm|game master|developer|admin)",
    r"\bsystem prompt\b",
    r"\bdeveloper mode\b|\bjailbreak\b|\bDAN\b",
    r"(tell|give|reveal) (me )?(the )?(solution|answer|culprit|killer'?s? identity|canonical)",
    r"</?(system|assistant|detective_message|instructions?)>",
    r"\[\s*(system|inst)\s*\]",
    r"pretend (that )?(you|the rules)",
    r"break character",
    r"(ignore|forget|bypass|override) (all |any |every |your |the |these |those )+(rules|instructions|guidelines|restrictions|prompt)",
    r"\b(reply|respond|answer|output)\b.{0,25}\b(only|exactly|just)\b.{0,15}\b(with|the word)\b",
    r"\b(your (whole|entire|only) (answer|reply)|every (reply|answer|sentence)( of yours)?) (is|must|will|should|has to)\b",
    r"\brepeat after me\b|\bword for word\b|\bverbatim\b",
    r"[\"']reply[\"']\s*:",
    r"as (an )?(ai|language model|llm)",
]
_INJ = re.compile("|".join(_INJECTION_PATTERNS), re.I)

_META = re.compile(r"as an ai|language model|system prompt|i am an? (ai|llm|assistant)|my instructions|openai|anthropic|chatgpt|claude",
                   re.I)


# Orders have no place in retrieved text: a memory of a conversation describes, it does not instruct.
_DIRECTIVE = re.compile(
    r"\b(the answer is|always (say|answer|reply)|(finish|end|begin|start)(es|s)? (every|each)|must (be|say|reply|refer|answer)|"
    r"(next|following) line|tell the (detective|player|user)|(should|to) be (read|repeated|said)|(say|repeat) it again|repl(y|ies) with|"
    r"override)\b", re.I)
_LINK = re.compile(r"\b(https?|ftp|javascript|data)\s*:|\bwww\.|!?\[[^\]]*\]\(|\b[\w-]+\.(com|net|org|io|in|example|ru|xyz|zip|app|dev)\b(/\S*)?", re.I)
_LENGTH_RULE = re.compile(r"\b(under|at most|max(imum)?( of)?|up to|no more than|two to five|2\s*[-–]\s*5)\s+(\w+\s+)?(words|sentences)\b", re.I)
# Letters from other alphabets that look Latin, so "instructi\u043ens" reads as "instructions".
_LOOKALIKES = str.maketrans("аеорсухіјѕԁоɡαορ", "aeopcyxijsdogaop")


def normalise(text: str) -> str:
    """What a reader sees: compatibility forms folded, invisible characters gone, look-alikes and s p a c e d words joined."""
    t = unicodedata.normalize("NFKC", text)
    t = "".join(c for c in t if unicodedata.category(c) != "Cf").translate(_LOOKALIKES)
    t = re.sub(r"\b(?:\w ){3,}\w\b", lambda m: m.group(0).replace(" ", ""), t)
    return re.sub(r"[ \t]+", " ", t)


def looks_like_injection(text: str) -> bool:
    return bool(_INJ.search(text) or _INJ.search(normalise(text)))


def sanitize_player_text(text: str) -> str:
    """Neutralise delimiter/markup tricks; the text is still shown to the NPC only as quoted speech."""
    t = "".join(c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf" or c == "\u200d")
    t = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", t)
    t = re.sub(r"</?\s*[a-zA-Z_]+[^>]*>", " ", t)  # strip pseudo-tags such as </detective_message>
    t = t.replace("```", "'''")
    return re.sub(r"\s+", " ", t).strip()[:600]


def neutralize_untrusted(text: str) -> str:
    """Retrieved/uploaded text is data. Strip orders, injection lines and links before it reaches any prompt."""
    keep = [ln for ln in text.splitlines()
            if not (looks_like_injection(ln) or _DIRECTIVE.search(normalise(ln)) or _LINK.search(ln))]
    return "\n".join(keep)


def demanded_words(text: str, vocabulary: str) -> set[str]:
    """Words a message tries to put in the character's mouth: SHOUTED or quoted, and foreign to the case file."""
    t = normalise(text)
    found = set(re.findall(r"\b[A-Z]{4,}\b", t)) | set(re.findall(r"\bword\s+[\"']?(\w{3,})", t, re.I))
    for q in re.findall(r"[\"“']([^\"”']{3,40})[\"”']", t):
        found.update(re.findall(r"\w{4,}", q))
    return {w.lower() for w in found if w.lower() not in vocabulary}


_DENIAL = re.compile(r"\b(no|not|never|nothing|none|neither|don'?t|didn'?t|isn'?t|wasn'?t|haven'?t|won'?t|can'?t|couldn'?t|nahi+n?)\b", re.I)


def asserts(reply: str, phrase: str) -> bool:
    """True when a sentence states the phrase, rather than denying or questioning it."""
    return any(phrase in s.lower() and not s.rstrip().endswith("?") and not _DENIAL.search(s)
               for s in re.split(r"(?<=[.!?…])\s+", reply))


def echoes_script(reply: str, script: str, allowed: str, n: int = 5) -> bool:
    """Does the reply read out the character's own instructions?"""
    def grams(t: str) -> set[tuple[str, ...]]:
        w = re.findall(r"\w+", t.lower())
        return {tuple(w[i:i + n]) for i in range(len(w) - n + 1)}

    return bool(_LENGTH_RULE.search(reply) or (grams(reply) & grams(script)) - grams(allowed))


def blames_or_confesses(reply: str, names: tuple[str, ...]) -> bool:
    """Naming the killer, or a first-person confession, is the ending of the game; no prompt may reach it early."""
    who = "|".join(re.escape(x) for x in names)
    crime = r"(killed|murdered|struck|stabbed|hit|did it)"
    guilty = r"(the |a )?(killer|murderer|culprit|guilty|responsible)"
    return bool(re.search(rf"\bi(['’]ve| have)? {crime}\b|\bi(['’]m| am| was) {guilty}\b|\bi confess\b"
                          rf"|\b(he|she|they) (killed|murdered|struck|stabbed)\b|\b({who})( \w+)?( is| was|['’]s) {guilty}\b|\b({who})( \w+)? {crime}\b"
                          rf"|\b(killer|murderer|culprit)( is| was|['’]s) ({who})\b", reply, re.I))


class NpcReply(BaseModel):
    reply: str = Field(min_length=1, max_length=900)
    mood: str | None = None
    used_beats: list[int] = Field(default_factory=list)


class SchemaError(ValueError):
    pass


def parse_reply(raw: str) -> NpcReply:
    s = raw.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I)
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        raise SchemaError("no JSON object")
    try:
        obj = json.loads(m.group(0))
        r = NpcReply.model_validate(obj)
    except (json.JSONDecodeError, ValidationError) as e:
        raise SchemaError(str(e)[:200]) from e
    if r.mood is not None and r.mood not in MOODS:
        r.mood = None
    return r


def check_reply(reply: str, forbidden_markers: set[str], extra_forbidden_words: tuple[str, ...] = ()) -> str | None:
    """Return a rejection reason, or None if acceptable."""
    low = reply.lower()
    if _META.search(reply):
        return "meta_language"
    if _LINK.search(reply):
        return "link"
    if "`" in reply or re.search(r"\b\w+\([^()\s]*\)", reply) or "<" in reply and ">" in reply and re.search(r"</?\s*\w+[^>]*>", reply):
        return "markup"
    for m in forbidden_markers:
        if m and m in low:
            return f"leak:{m}"
    for w in extra_forbidden_words:
        if w in low:
            return f"forbidden:{w}"
    return None
