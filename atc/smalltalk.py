"""Thanks, goodbyes, speech-recognition noise and unfinished calls.

None of these ask ATC for anything, so they must not cost the pilot a pending
readback, move the flight on, or be answered with "say again".

Whisper was trained on video subtitles. On a keyed microphone without speech it
writes "Thank you for watching!", "Thank you." or "Bye." These are only taken as
something a pilot said when the call also names a callsign or an agency.
"""

from __future__ import annotations

import re

_FILLER = r"(?:u+h+|u+m+|e+r+m*|a+h+|o+h+|h+m+|m+h*m+|you|so|well|okay|ok)"
_FILLER_RE = re.compile(rf"{_FILLER}(?: {_FILLER})*")

# Subtitle lines that nobody says on a radio.
_SUBTITLE_RE = re.compile(
    r"(?:thank you|thanks)(?: (?:so|very) much)? for (?:watching|viewing|listening)"
    r"(?: .*)?"
    r"|(?:please )?(?:like and |don't forget to )?subscribe\b.*"
    r"|(?:i'll |we'll )?see you (?:in|on) the next (?:video|one|episode)\b.*"
    r"|(?:subtitles?|captions?|transcri\w+|translat\w+) (?:by|from)\b.*"
    r"|.*\bamara org\b.*")
_THANKS_FOR_WATCHING_RE = re.compile(
    r"(?:thank you|thanks)\b.*\b(?:watching|viewing|listening)")

# "for the help", "for your great service today": only words like these may
# follow, so that a request in the same call is never swallowed.
_FAVOUR = (r" for (?:(?:all|the|your|a|great|good|nice|excellent) )*"
           r"(?:help|assist|assistance|service|services|support|control|work|"
           r"job|guidance|flight|ride|info|information|time|patience|"
           r"everything|picture|today)")
_THANKS = (r"(?:(?:many|big) )?(?:thanks|thank you|cheers|much appreciated|"
           r"(?:really )?appreciate (?:it|(?:the|your) \w+)|"
           r"(?:good|great|nice) (?:job|work)|well done)"
           rf"(?: (?:very|so) much| a lot| again)?(?:{_FAVOUR})?")
_FAREWELL = (r"(?:(?:have a )?(?:very )?(?:good|nice|great|lovely) "
             r"(?:day|night|one|flight|weekend)|have a good evening|"
             r"good ?bye|bye(?: bye)*|so long|take care|signing off|"
             r"(?:see|talk to|catch) (?:you|ya)(?: (?:later|soon|around))?)")
_GREETING = r"(?:hello|hi|hey|good (?:morning|afternoon|evening))"
_LINK = (r"(?:and|for|now|then|today|all|again|everyone|guys|gentlemen|sir|"
         r"ma'am|too|to you|you too|likewise|from us|over|out|"
         rf"{_FILLER})")
_THANKS_RE = re.compile(rf"\b{_THANKS}\b")
_FAREWELL_RE = re.compile(rf"\b{_FAREWELL}\b")
_GREETING_RE = re.compile(rf"\b{_GREETING}\b")
_LINKS_RE = re.compile(rf"(?:{_LINK} ?)*")

_THANKS_FOR_HELP_RE = re.compile(
    r"\b(?:thanks|thank you)(?: (?:very|so) much| a lot| again)?"
    r"(?: for (?:(?:all|the|your|great|good|nice) )*"
    r"(?:help|assist|assistance)\b)", re.IGNORECASE)

_OPEN_REQUEST_RE = re.compile(
    r"(?:(?:i|we)(?: have|'ve got| got)? )?(?:(?:a|with a|one|with) )?"
    r"(?:request|requesting|question)")
_STAND_BY_RE = re.compile(
    r"(?:(?:sorry|okay|ok|please|uh|um|just) )*"
    r"(?:stand ?by|wait one|one moment|hold on|just a (?:second|moment|sec))"
    r"(?: (?:please|sorry|one|a (?:second|moment)))*")
_CUT_OFF_RE = re.compile(
    r"\b(?:the|a|an|my|our|and|or|of|with|from|is|are|i'm|we're)$")

_ACKNOWLEDGEMENT = (
    r"(?:yes|yeah|yep|affirm|affirmative|okay|ok|alright|understood|got it|"
    r"will do|sure|(?:that's |that is )?right|vacat(?:e|ing)(?: (?:to the )?(?:left|right))?|sir)")
_ACKNOWLEDGEMENT_RE = re.compile(rf"{_ACKNOWLEDGEMENT}(?: {_ACKNOWLEDGEMENT})*")
_REPORT_RE = re.compile(
    r"(?:(?:yeah|yes|okay|and|we're|we are|i'm|i am|we've|now|currently|just|"
    r"already) )*"
    r"(?:passing|passed|crossing|climbing|descending|levell?ing(?: off)?|level|"
    r"established|maintaining|steady|abeam|overhead|leaving|"
    r"proceeding|on (?:course|heading|(?:my|our) way)|en ?route)\b(?! ?\?)")
_ASKS_RE = re.compile(
    r"\b(?:request\w*|need|want|like to|can|could|may|please|where|what|which|"
    r"when|how|why|vectors?|clearance|cleared|taxi|land|landing|takeoff|"
    r"take off)\b")


def _words(body: str) -> str:
    body = body.lower().replace("’", "'")
    return re.sub(r"[^a-z0-9']+", " ", body).strip()


def classify(body: str, *, addressed: bool) -> str:
    """What a call without any ATC content is, or "" if it may have content.

    `body` is the transmission without callsign and agency name; `addressed`
    says that at least one of them was spoken. Returns "noise", "filler",
    "thanks", "farewell" or "greeting".
    """
    text = _words(body)
    if not text:
        return ""
    if _SUBTITLE_RE.fullmatch(text):
        if addressed and _THANKS_FOR_WATCHING_RE.match(text):
            return "thanks"
        return "noise"
    if _FILLER_RE.fullmatch(text):
        return "filler" if addressed else "noise"

    rest, farewells = _FAREWELL_RE.subn(" ", text)
    rest, thanks = _THANKS_RE.subn(" ", rest)
    rest, greetings = _GREETING_RE.subn(" ", rest)
    if not (farewells or thanks or greetings):
        return ""
    if not _LINKS_RE.fullmatch(re.sub(r"\s+", " ", rest).strip()):
        return ""
    if not addressed and text in ("thank you", "thanks", "bye", "goodbye",
                                  "good bye", "bye bye", "thank you very much",
                                  "thank you so much", "hello", "hi", "hey"):
        return "noise"
    if farewells:
        return "farewell"
    return "thanks" if thanks else "greeting"


def without_thanks_for_help(text: str) -> str:
    """Drop "thanks for the help", which is not a call for help."""
    return _THANKS_FOR_HELP_RE.sub(" ", text)


def is_open_request(body: str) -> bool:
    """"Colt 1, request": the pilot has a request but has not said it."""
    return bool(_OPEN_REQUEST_RE.fullmatch(_words(body)))


def is_stand_by(body: str) -> bool:
    """The pilot asks ATC to wait."""
    return bool(_STAND_BY_RE.fullmatch(_words(body)))


def is_cut_off(body: str) -> bool:
    """A few words that stop in the middle: "let's go to the"."""
    text = _words(body)
    return len(text.split()) <= 6 and bool(_CUT_OFF_RE.search(text))


def is_acknowledgement(body: str) -> bool:
    """"Yes, okay", "that's right", "vacating right": nothing to answer."""
    return bool(_ACKNOWLEDGEMENT_RE.fullmatch(_words(body)))


def is_plain_report(body: str) -> bool:
    """A flight report that asks for nothing: "passing Exit West 1000 feet"."""
    text = _words(body)
    return bool(_REPORT_RE.match(text)) and not _ASKS_RE.search(text)
