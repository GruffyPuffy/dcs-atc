# ATC Simulator — Behaviour Reference

This document describes what the ATC trainer understands, how it replies, and
how it tracks each pilot. It is the contract between the pilot (you, on SRS) and
the bot. Keep it in sync with `atc/brain.py` and `atc/airspace.json`.

The bot is **rules-based and deterministic**. An optional language model can
help with calls the rules do not understand, but it never decides anything about
the flight (see `deploy/dcs/README.md`). Speech is transcribed by
Whisper, matched against regexes that tolerate common STT errors, and answered
with canned phraseology. Live aircraft positions come from the DCS state bridge
(`bridge/dcs_state_hook.lua`), which lets replies be distance- and
traffic-aware.

---

## 1. Radio / channel

| Item | Value |
| --- | --- |
| Tower frequency | 270.000 MHz AM (Kutaisi) — configurable with `--freq` |
| ATIS frequency | 270.500 MHz AM (Kutaisi) — configurable with `--atis-freq` |
| SRS | Bot joins as an External AWACS Mode client (password `atc`) |
| Coalition | Blue (2) |

Pilots call the tower; the tower answers. The bot only responds to transmissions
on its configured frequency. ATIS broadcasts on its own frequency (see §10).

**Agency naming (Master Arms convention):** an agency identifies itself by
**role** — *"Tower"*, *"Ground"*, *"Control"* — not the full name. The full name
(*"Kutaisi Control"*) is only used by the **pilot** when initiating contact, or
by AWACS when handing off. So the bot replies *"Colt 1, Tower, …"*, never
*"Colt 1, Kutaisi Tower, …"*. The short name is derived from the configured name
in `airspace.json` (last word).

---

## 2. Callsign recognition

The bot reads the **player-slot callsigns from the loaded mission** (`env.mission`
via the state bridge's `callsigns` op), so it only reacts to flights that actually
exist. In TTI Caucasus that is 14 flights: Anvil, Boar, Chevy, Colt, Dodge,
Enfield, Ford, Hawg, Heavy, Hornet, Pontiac, Springfield, Uzi, Viper.

STT mangles callsigns, so matching is tolerant:

- The decoder is **biased toward this mission's callsigns**: the actual flight
  names are passed as `hotwords` to faster-whisper (callsigns first, then
  agencies and standard phraseology — see `phonetics.stt_hint`). A misheard
  callsign is the one error the bot cannot recover from, so it gets the
  strongest bias.
- flight-name variants are **generated from phonetic confusion rules**
  (`atc/phonetics.py`), not hand-listed. Voiced/unvoiced pairs swap
  (`t`↔`d`, `p`↔`b`, `k`↔`g`), nasals blur (`m`↔`n`), vowels drift
  (`o`↔`u`, `a`↔`e`), and droppable letters (`l`, `r`, `t`, `d`, `h`) may vanish.
  So `Colt` yields `cold`, `bolt`, `coat`, `cult`, `kolt`, `cort`, … and
  `Ford` yields `fort`, `fold`, `vord`, … Variants that are themselves number
  words (e.g. `four` for `Ford`) are dropped to avoid false matches.
- **multi-word fractures** are handled (e.g. `spring fail` / `springPill` →
  `Springfield`), and a **fuzzy recovery** (edit distance, capped and
  margin-checked) catches mishearings the rules miss — but only when a flight
  number is present, so a bare word never becomes a callsign.
- **speaker attribution** (training heuristic): a transmission that carries no
  callsign is attributed to the **known speaker** — once we have learned who is
  on the radio (SRS player name → callsign), their callsign is used even when
  STT dropped or mangled it, so the pilot is not forced to repeat just to
  satisfy STT. A speaker we have **never** identified is not guessed at on a
  multi-pilot server; in solo training, a call that *resembles* the only pilot
  online is attributed to them.
- flight numbers accept digits or spoken words, including homophones
  (`one`/`won`, `two`/`to`/`too`, `three`/`tree`, `four`/`for`, `eight`/`ate`)
- both `Colt 1` and `Colt 1-1` (flight + element) are recognised
- the name↔number separator may be a space, hyphen, **or comma** (`Ground,
  Springfield, 11` — STT punctuates the callsign at a pause), but a comma is
  never read as an element separator, so `Colt 1, two-ship` is `Colt 1` (not
  `Colt 1-2`).
- when a transmission names **more than one** flight (a readback like `Climbing
  to Ford 15, Springfield 1` names Ford *and* the sender), the **speaker's own**
  callsign wins — a flight name that merely appears in the message never hijacks
  the transmission.

Examples: `cold tree` → `Colt 3`, `kolt 2` → `Colt 2`, `fort 2` → `Ford 2`,
`hog 1` → `Hawg 1`, `vyper 1` → `Viper 1`, `springfeeld 2` → `Springfield 2`.

### Identity: SRS name ↔ individual callsign

A pilot has **two** names and the bot keeps both. The **SRS/DCS player name**
(e.g. `Caveman`) is the `player` field the state bridge reports
(`Unit:getPlayerName()`); this is what SRS puts in the voice packet and what the
radar/position lookup keys on. The **individual callsign** (e.g.
`Springfield 1-1`)
is what the pilot *says*; the brain learns the mapping the first time they
identify (*"Ground, Springfield 1-1"* → `remember_speaker("Caveman", "Springfield 1-1")`),
and from then on addresses their automatic calls (CTR warning, go-around) by
callsign.

The mapping is also **seeded** from the live unit list when DCS happens to name
the slot after its callsign (`Unit:getName()` → `"Springfield11"` →
`Springfield 1-1`), so a known slot is recognised *before* the pilot transmits. A
unit name that is not a callsign shape is deliberately never used: a dynamically
spawned slot is named after the airbase, type and index
(`Kutaisi_F/A-18C Lot 20_2- 1`) and carries no callsign at all, so those pilots
are learned from what they say, as above.

The individual callsign is **set once per DCS spawn**. Caveman in `Adder11` is
seeded internally as `Adder 1-1` (flight 1, element 1). The final digit is the
element number, so every flight lead's individual callsign ends in `1`
(`Adder 1-1`, `Adder 2-1`, `Adder 3-1`, `Adder 4-1`). Wingmen use element
numbers `2`, `3`, and `4` within their flight (for example, `Adder 1-2`,
`Adder 1-3`). The flight callsign (`Adder 1`, `Adder 2`, etc.) remains
available for flight-level pilot calls.

ATC's spoken reply address is configurable per airfield with
`address_lead_by_individual_callsign` in `airspace.json`. It is enabled for
Kutaisi and Gudauta, so ATC addresses the lead as `Adder 1-1` (“Adder one one”)
even when the flight reports one-ship. Set it to `false` to restore the prior
formation-sensitive behavior, where a reported one-ship lead is addressed by
the flight callsign (`Adder 1`). Wingmen continue to be addressed by their own
individual callsigns. A DCS slot named `Adder1` is represented internally as
`Adder 1`; with individual addressing enabled, ATC replies to it as
`Adder 1-1`.
Callsign element digits are spoken separately, so `Adder 1-1` is synthesized as “Adder one one.”
STT cannot jump Caveman to another element because a garbled phrase sounded like
another flight. To fly a different callsign they must **respawn in another
slot** and check in again. Leaving the server, or a DCS unit-name change, clears
the binding so the new spawn can seed or announce.

The two are linked but neither implies the other: the DCS player name is **not**
in the callsign, and the SRS name is **not** in the position data as a callsign.
SRS reports the DCS player name as its client name (the SRS client's
`LastSeenName` comes straight from the DCS GameGUI/export player info), so in the
common case they match by construction; the bot still normalises both ways
(case/separator-insensitive). **The trailing digit is significant** — DCS appends
a number to make duplicate names unique (`Caveman` and `Caveman-1` can be two
*different* players), so it is never stripped.

Because a mission like TTI has **many** client slots sharing one callsign
(several `Springfield11` aircraft), the radar lookup resolves the transmitting
**speaker** to a live unit in confidence order: (1) `player` == SRS name, (2)
`player` == the callsign the brain already learned for that speaker, (3) the SRS
name is a slot callsign and a unit's own name implies the same individual callsign,
(4) the SRS-reported client position matches exactly one unit, (5) solo — the one
pilot online. It returns **None on ambiguity** and never guesses by unit name, so
radar never binds to the wrong aircraft (see `state_client.resolve_player_unit`).

If a callsign is recognised but the request is not understood, the tower replies
**"say again"**. A readback that is still owed stays owed.

Some calls ask for nothing, and never change the flight or a pending readback
(`atc/smalltalk.py`):

| Pilot says | Reply, on every agency |
| --- | --- |
| "Colt 1, thank you" | "Colt 1-1, Tower, you're welcome." |
| "Thanks for the help, good day, Colt 1" | "Colt 1-1, Tower, good day." |
| either of these while a readback is owed | silence; the reminder still comes |
| "Tower, good day, Colt 1" as the first call | a check-in: "Colt 1-1, Tower." |
| "Colt 1, request" | "Colt 1-1, Tower, go ahead with your request." |
| "Colt 1, stand by" | silence |
| "Colt 1, passing Exit West 1000 feet" (in flight, nothing expected) | "roger" |
| "uh", or a sentence cut off after a few words, without a callsign | silence |
| "yes, okay", "that's right", "vacating right" | silence |

"Thank you for watching!", "Thank you." and "Bye." **without** a callsign are
ignored: Whisper writes such subtitle lines when it hears only noise.

#### Questions, on any agency at any time

A question is answered without touching the flight: phase, clearances and a
readback that is still owed stay as they were (`atc/questions.py`). It must be
the whole call. "On final, wind check" is a landing call. "Say again" right
after an answer repeats the answer.

| Ask, for example | Answer |
| --- | --- |
| "say altimeter", "how's the weather", "say time", "field elevation" | from the live mission |
| "wind check", "active runway", "radio check" | as before |
| "is the runway clear?", "anyone on the runway?" | "no traffic on runway 25" (never "clear", which sounds like a clearance) |
| "what number am I?", "who is ahead of me?" | "you are number 2, traffic ahead is 3 miles east of Kutaisi" |
| "how many in the pattern?", "anyone on final?" | how many, and where the nearest is |
| "any traffic?" | "traffic, 2 o'clock, 5 miles, Angels 8" within 20 miles; on the ground, Ground counts taxiing aircraft |
| "any delay?" | from the runway |
| "am I cleared to land / for takeoff?" | "affirm, ..." or "negative, ...", without saying "takeoff" or "cleared" when it is not so |
| "which exit / entry do I use?", "what's my assigned altitude?", "which way is the break?" | what was assigned |
| "where am I?", "how far out are we?", "are we inside the control zone?" | from radar |
| "how high can I go?", "how far to base?", "are there others inbound?" | the cleared altitude, from radar, how many |
| "minimum safe altitude?", "any high terrain?" | highest ground within 5 miles plus at least 1000 feet, in whole thousands |
| "where is my wingman?", "where is Colt 2?" | distance and direction from the field |
| "what channel is Tower on?", "who am I talking to?", "what's my callsign?" | the plain answer |
| "where is the tanker?", "any bandits?" | "Ask Stingray on channel 3." |
| "request low approach" | "unable", with what is available instead |

Stingray answers traffic, position, tanker and wingman questions with its own
tactical services (§11).

If **no** callsign is recognised, the behaviour depends on how many pilots are
online:

- **Single-pilot (training) server** — the bot replies **"say again with your
  callsign"**, so a forgotten callsign (or a garbled transmission) is not met
  with silence. The most common trainee slip — dropping the callsign — is
  answered explicitly instead of being ignored. Solo mode is detected
  automatically from the live player count (see §7).
- **Multiple pilots** — the bot stays silent (it assumes the transmission was
  for someone else), so it never steps on another flight's calls.

**Dynamic slots.** A dynamically spawned slot has no mission callsign to learn
(the unit name is synthetic, e.g. `Kutaisi_F/A-18C Lot 20_2-1`), and STT may
never render the radio callsign recognisably (*"Pontiac 11"* heard as *"contact
one"*). Since `remember_speaker` only runs once a callsign **was** understood,
such a pilot could never satisfy the "say again" prompt — it would repeat
forever. So when **no** pilot is known to be online, the bot stays silent rather
than prompting; the prompt is reserved for a pilot we can place, who simply
needs to say their callsign. The bot never puts the SRS player name on the air
as a callsign.

A pilot acknowledging a **frequency change** ("Colt 1, channel 8, push") gets
**no reply at all** — the transmission was a handoff, and answering would only
step on the next controller's first call. Spoken channel numbers and the
"pushing / switching / going to" forms count too ("channel seven",
"pushing channel three"): STT writes what it *hears*, so a digits-only match
would reject nearly every real readback.

Both SOP answers count: *"Tower on 7, Adder11"* from a single aircraft and
*"Adder1, channel 7, push"* from a flight.

A pilot **requesting** a frequency change instead ("request channel change",
"request Stingray") *is* answered. This is a **trainer**, so a pilot may ask to
move to **any agency from any agency** — we do not know what they want to
practise. Naming an agency ("request Control", "request Tower", "request
Ground", "request Stingray") sends them to that agency's channel and sets their
phase to match, so the new agency does not treat them as if they had never left.
A request naming no agency uses the SOP "next" step for where they are (an
airborne departure to Stingray, an arrival to Tower, a pilot on Ground to Tower,
a pilot on Stingray back to Control). A request is never met with silence or
"say again", so a pilot can always move on rather than being stuck on one
channel.

> If the state bridge is unavailable, the bot falls back to a built-in list of
> common flight names. Tune the confusion rules in `atc/phonetics.py`
> (`CONFUSIONS`, `DROPPABLE`, `KNOWN_ERRORS`).

---

### Callsign by squawk

**Until the taxi clearance your squawk is your callsign; after it your callsign is
fixed.** The codes are those of the MA lineup kneeboard (`transponder.py`): 0300 is
Adder 1-1, 0301 is Adder 1-2. Any slot will do, also a dynamic one.

| Squawk | Callsign | Told by |
|---|---|---|
| of your slot, none, or not in the list | as without a squawk | - |
| of another callsign, before taxi | that one | text on your screen, and Ground when you had called already: "Adder 1-1, Ground, your squawk is 0204, new callsign Colt 2-1." |
| of a callsign that somebody has | stays | text, and Ground |
| changed after the taxi clearance | stays | text only |

- A code counts after 5 seconds, so turning dials past others does nothing, and at the
  earliest 10 seconds after you took the aircraft (SRS still tells the last code then).
- A new lead starts afresh with Ground. A new wingman is in the flight of the lead at once.
  Everybody in the aircraft gets the new callsign, and a new debrief file begins.
- Two can swap places: the first is told that the code is in use, until the other has changed.
- Who sits down in a slot whose callsign is in use, has none until they squawk or say one.
- After landing it counts again once you are cleared to the ramp and stand still. A start in
  the air (or a restart of the bot) counts until the first call.

All of it is in `squawk_names.py`: the rest of the bot sees an aircraft with another slot
name, as after a respawn.

## 3. Phraseology the bot understands

| Pilot says (examples) | Intent | Tower replies |
| --- | --- | --- |
| "Colt 1", "Colt 1, check", "Colt 1 flight" | **flight check-in** | *(silent for a flight, on every channel and every time: it is flight-internal, and each wingman answers with their number: "2", "3", "4" …)* A single aircraft gets "Colt 1, Tower." See §11, Ground |
| "Ground, Colt 1" / "Tower, Colt 1" / "Kutaisi Tower, Colt 1" | **check-in** | "Colt 1, Ground." / "Colt 1, Tower." (all three agencies answer; the full agency name counts as part of the address) |
| "Ground, Colt 1, two-ship Hornets on Ramp South" | **check-in + position** (no ATIS) | "Colt 1, Ground, weather is CAVOK. Wind 270, 2 knots, runway 25 in use, QNH 2992." (Ground reads out the weather when the pilot has not listened to ATIS) |
| "…with information Charlie" | **check-in + ATIS** | "Colt 1, Ground, runway 25 in use, QNH 2992." (the pilot already has the weather from ATIS) |
| "Ground, Colt 1, ready to copy clearance" | **clearance** | "Colt 1, Ground, after departure Exit West, 1500 ft or below." (exit + turn follow the active runway) |
| "After departure Exit West, 1500 ft or below, Colt 1" | **readback** | "Colt 1, Ground, readback correct, advise when ready for taxi." |
| "Ground, Colt 1, requesting taxi" | **taxi** | "Colt 1, Ground, cleared taxi Sierra Echo and hold short runway 25." |
| "Cleared taxi Sierra Echo and hold short runway 25, Colt 1" | **readback** | *(silent — the next step is the hold-short report)* |
| "Colt 1, holding short runway 25" | **hold short** (after taxi) | "Colt 1, Ground, contact Tower on channel 7." |
| "Tower, Colt 1, at runway 25, ready for departure" | **departure** (after taxi/holding) | "Colt 1, Tower, line up and wait runway 25." |
| "Tower, Colt 1, airborne" / "…wheels up" / "…off the ground" | **departure report** (after takeoff) | "Colt 1, Tower, contact Control on channel 8." ("wheels up" is the MA call; "wheels up on the go" is a touch-and-go report, see "The circuit" in §7) |
| "Tower, Colt 1, ready for departure" (**while an arrival**) | **wrong call** | "Colt 1, Tower, negative, report runway in sight for landing." (never clears a takeoff for a pilot who is inbound/landing) |
| "Line up and wait 25, Colt 1" | **readback** | *(silent)* — then, once the aircraft is actually **lined up** (at the threshold, pointing down the runway, stationary), the monitor issues the takeoff clearance unprompted. The clearance does **not** follow the readback alone: the pilot has only acknowledged the instruction, they may still be taxiing on. The assigned left or right turnout is spoken; a straight-out departure gets "fly runway heading". |
| "Control, Colt 1, at 1500 ft" | **departure check-in** | "Colt 1, Control, radar contact, climb to the assigned Angels level (12–18)." |
| "Climbing to Angels [assigned level], Colt 1" | **climb readback** | *(silent)* — then, once at that level, "Colt 1, Control, contact Stingray on channel 3." (Stingray is a real controller — see §11) |
| "Kutaisi Control, Colt 1, inbound 35 miles north at Angels 12" | **inbound** | "Colt 1, Control, radar contact, turn right heading 150 to join via Entry East." (heading **and turn** computed from the live position; a pilot already pointing at the gate gets "fly heading 150" instead; entry is the best/straight-in gate for runway 25) |
| "150 to join via Entry East, Colt 1" | **readback** | "Colt 1, Control, descend and maintain 5000 feet." (far out) / "…descend to 1500 feet." (within 15 NM of the entry) — the descent is **stepped by distance** |
| "Descend to 1500 feet, Colt 1" | **readback** | *(silent)* — Control pushes Tower when the inbound flight enters the assigned entry's lead-in zone while closing on it. Entry arc/CTR are late fallbacks. |
| "Tower, Colt 1, Entry East" | **entry** | "Colt 1, Tower, report runway in sight." |
| "Tower, Colt 1, runway in sight" | **runway in sight** | "2-ship Colt 1, Tower, cleared for left overhead break runway 25." (the "2-ship" prefix appears once a formation size has been heard) | |
| "cleared for left overhead break runway 25, Colt 1" | **readback** | *(silent)* |
| "Colt 1, in the break" | **in the break** | *(silent)* (optional) |
| "Colt 1, turning final" | **turning final** | *(silent)* (optional) |
| "Tower, Colt 1, on final" | **final** | "Colt 1, Tower, wind calm, runway 25, cleared to land." |
| "Tower, Colt 1, runway vacated" / "…rolling off runway 25" | **vacated** | "Colt 1, Tower, contact Ground on channel 6." (normally Tower pushes you to Ground **unprompted** once you roll off the runway — see §7; both MA's "rolling off" and the standard "vacated" are accepted) |
| "Ground, Colt 1, rolling off runway 25, requesting taxi to parking" | **taxi to parking** | "Colt 1, Ground, cleared taxi to Ramp North via Alpha November." |
| "Colt 1, checking in" / "with you" | **check-in** | "Colt 1, Tower, roger." |
| "Colt 1, radio check" | **radio check** | "Colt 1, Tower, loud and clear." |
| "Colt 1, help" / "Control, Colt 1, help" / "help" | **help** | a short, state-aware hint (see §3a); the `trainer,` prefix is optional |
| "Colt 1, channel seven, push" / "…pushing channel three" | **frequency-change ack** | *(silent — the pilot is switching; spoken numbers and "pushing/going to" are accepted, not just "channel 7")* |
| "Control, Colt 1, request Stingray" / "…request channel change" | **frequency-change request** | "Colt 1, Control, contact Stingray on channel 3." (any agency to any agency; naming none uses the SOP next step — so a pilot who asks can never be stranded) |
| "Control, Colt 1, request landing" | **landing request** | "Colt 1, Control, contact Tower on channel 7." (same as an "on final" call — it is a request to be handed over, not a clearance) |

**Other ways to say it.** The table is the main flow. These calls are also
understood. They answer the pilot without changing the flow:

| Pilot says (examples) | Reply |
| --- | --- |
| "Tower, Colt 1, wind check" / "…say wind" | "Colt 1, Tower, wind 210, 8 knots." Tower still expects the same next call. |
| "speed check" / "say my speed" | What radar measures, and the limit there: "ground speed 485 knots, no speed restriction." or "ground speed 320 knots, 300 knots or less inside the control zone." On the ground only the speed. |
| "any speed restrictions?" / "say my cleared airspeed" | Only the limit: "no speed restriction." or "300 knots or less inside the control zone." There is none outside the control zone. |
| "Ground, Colt 1, ready to copy clearance, exit north" | The clearance with Exit North, if the active runway allows it. Otherwise "unable Exit East, after departure Exit West, …". Also: "northern departure", "exit north if possible", "heading out to the north" at check-in. |
| "Colt 1, request exit north" after the clearance | Ground gives a new clearance with that exit, also while taxiing. Tower, before line-up: "Exit North approved." |
| "Colt 1, button seven" / "preset seven" / "push to tactical" | *(silent)*, the same as "channel seven" / "push to Stingray" |
| "Stingray, Colt 1, what's my position from Bulls?" | The radar position. |
| "marking Kutaisi, two, eight, six, four, forty five" / "marking Kutaisi to the west, 30 miles" | Understood as a position and answered from radar |
| "Control, Colt 1, departing Kutaisi Exit West, inbound Romeo 82" / "we do not wish to return to Kutaisi" | Treated as a departure (climb), not as an arrival |
| "073, entry east, Colt 1" | Accepted as the readback of the join |
| "Kutaisi Tower, Colt 1" on Ground's frequency | "Colt 1, this is Ground. Tower is on channel 7." |
| "Colt 1, say runway in use" | "Colt 1, Tower, runway 25 in use." |
| "Control, Colt 1, what's my assigned altitude?" | The current climb or descent, repeated |
| "Ground, Colt 1, at Bravo, requesting taxi" right after landing | Taxi to parking. Name the runway to go out again. |
| "Ground, Colt 1, single Hornet on Ramp South, information Juliet" after parking | A new flight. No "reset" is needed. |
| "Colt 1, I want to report an F-16 on the ramp" | "roger" |
| "Tower, Colt 1, returning to land" right after takeoff | "report runway in sight" (once handed over: contact Control, who brings you home) |
| "Ground, Colt 1, request taxi back to parking" before departure | Taxi to parking, also from the hold point |
| "Colt 1, approaching entry east" / "almost at entry east" | "roger" within 10 NM of the entry. Farther out, the position is challenged. |

A wrong value is still corrected, however the call is worded.

Intent matching is order-sensitive: the first matching rule wins. Some rules
require a prior state (e.g. "ready for departure" only clears line-up if the
aircraft has already been cleared to taxi).

**Readbacks (Master Arms).** The bot expects a readback of the departure
clearance, the taxi clearance, the line-up, and the Control join. A readback is
only recognised in the phase where one is due, so a stray "roger" on Tower does
not trigger it. The line-up readback is special: it is what triggers the
**takeoff clearance** (see §11).

**When is a readback acknowledged?** Real (and MA) practice: a controller
acknowledges a correct readback **only when they have nothing else to say**. If
a next instruction follows, they just give it — no "readback correct". The bot
follows this rule:

| Readback | Next step? | Reply |
| --- | --- | --- |
| Ground runway/QNH ("25 in use, QNH 2992") | none | "readback correct, advise when ready for clearance" |
| Departure clearance | taxi request | "readback correct, advise when ready for taxi" (deviation, see below) |
| Taxi clearance | hold-short report | *(silent)* |
| Line-up | takeoff clearance | the takeoff clearance itself |
| Control join | the descent | the descent instruction |
| Control descent | Tower handoff | the handoff |
| Overhead-break clearance | in the break / on final | *(silent)* |

**Two deliberate deviations from the MA SOP** (decided 2026-12-25). The wiki
shows no ATC line in these cases, but pilots kept wondering whether they had
been heard, and it is always fine for ATC to say "readback correct". We train
pilots here, not controllers.

1. The **departure clearance** is always confirmed: it is long and has several
   items.
2. The **same correct readback given twice** within a minute, of any clearance,
   gets "readback correct": the pilot is asking whether ATC heard it.

An incorrect or incomplete readback is corrected by stating the expected item
directly: **"Negative, altitude 1500 ft or below."** The response uses the
expected value whether the pilot gave a wrong value or left it out. The bot
accepts one corrected readback by default. After the retry limit, it says **"No
need to repeat"** and clears the check so a fumbled readback never traps the
pilot.

Example dialogs (using the default one-retry setting):

**Successful readback**

```text
ATC:   Adder 1-1, Ground, after departure turn right Exit West, 1500 ft or below.
Pilot: After departure turn right Exit West, 1500 feet or below, Adder 1-1.
ATC:   Adder 1-1, Ground, readback correct, advise when ready for taxi.
```

**No readback**

```text
ATC:   Adder 1-1, Ground, after departure turn right Exit West, 1500 ft or below.
Pilot: (no reply for about 20 seconds)
ATC:   Adder 1-1, read back the clearance.
Pilot: After departure turn right Exit West, 1500 feet or below, Adder 1-1.
ATC:   Adder 1-1, Ground, readback correct, advise when ready for taxi.
```

**Wrong value, then correct**

```text
ATC:   Adder 1-1, Ground, after departure turn right Exit West, 1500 ft or below.
Pilot: After departure turn right Exit West, 1600 ft or below, Adder 1-1.
ATC:   Adder 1-1, Ground, negative, altitude 1500 ft or below.
Pilot: After departure turn right Exit West, 1500 feet or below, Adder 1-1.
ATC:   Adder 1-1, Ground, readback correct, advise when ready for taxi.
```

**Incorrect twice**

```text
ATC:   Adder 1-1, Ground, after departure turn right Exit West, 1500 ft or below.
Pilot: After departure turn right Exit West, Adder 1-1.
ATC:   Adder 1-1, Ground, negative, altitude 1500 ft or below.
Pilot: After departure turn right Exit West, Adder 1-1.
ATC:   Adder 1-1, Ground, negative, altitude 1500 ft or below. No further readback needed.
```

**Also confirmed:** if an earlier attempt at that clearance was incomplete, the
readback that **fixes** it *is* confirmed with "readback correct". Saying nothing
after a readback correction leaves the pilot unsure whether the correction
landed. Other clean first readbacks stay silent:

| Readback | Reply |
| --- | --- |
| First attempt, correct | *(silent — the rule above)* |
| Corrects a previously flagged readback | "readback correct." |

---

## 3a. Help (trainer aid)

Because this is a *trainer*, a pilot who is unsure what to do can call
**"<callsign>, help"** — the `trainer,` prefix is **optional**, so
"Control, Colt 1, help" and even a bare "help" work. "assist", "what do I do",
"what now" and "remind me" are accepted synonyms. The bot replies with a short
hint for the pilot's **current phase**, so it always tells them the *next* call
to make. It works on **every controller frequency** (Ground, Tower, Control, Stingray)
and in **every phase** — you never have to be on the "right" channel to ask for
help, and a bare "help" is attributed to the only online pilot.

Every hint is prefixed with a clear marker — **"Apollo suggests:"** — so it is
obvious the reply is training guidance, not a real clearance. (Apollo is the
Master Arms "Master of CTR" — a nod to the community whose SOP this trainer
follows.) The marker is the `help_prefix` variable in `phraseology.json`
(change it to taste, e.g. "Training hint").

| Pilot phase | Help reply (after the "Apollo suggests:" marker) |
| --- | --- |
| Idle (on the ground) | "contact Ground on channel 6 for clearance and taxi, then Tower on channel 7 for takeoff." |
| Cleared (clearance copied) | "read back your clearance, then request taxi." |
| Taxi | "taxi to runway 25 via Sierra Echo, then report holding short of runway 25." |
| Holding short | "you are holding short. Contact Tower on channel 7 and report ready for departure." |
| Line up | "line up and wait runway 25, then report ready for departure." |
| Departure | "you are cleared for takeoff runway 25. After departure Exit West, 1500 ft or below, then contact Control on channel 8." |
| Airborne (**on Tower**) | "contact Control on channel 8 and report your position and intentions." |
| Airborne (**already on Control**) | "report inbound when you turn back, or push Stingray on channel 3 once you are at your assigned Angels level (12–18)." — the hint is controller-aware, so it never tells a pilot who is *already* on Control to "contact Control" |
| Stingray (**or an air-start on Stingray**) | "you are with Stingray. Give a bullseye picture — **you are bullseye 008 for 33, angels 15** — then \"as fragged\". Ask for what you need in any order: picture, bogey dope, declare, a vector home or to the tanker, or training tasking. To head home, call \"bugout\" (or bingo / Miller Time / requesting RTB). Stingray will push Control between 25 and 80 miles from Kutaisi; if you have not heard the push by 25 miles, request Control. If you miss the push, you can still check in directly." — the hint states the pilot's **actual** bullseye position (computed from the mission bullseye and their live track), so they can check their numbers before calling them out. Without a bullseye or a live position it falls back to the generic example. |
| Inbound | "report entering the control zone, then report runway in sight." |
| Landing | "runway 25 is active. Report on final for landing clearance." |

The hint wording lives in `phraseology.json` (`help_*` templates); the
phase→template mapping is in `brain._help()`, which takes the controller the
pilot is talking to so the Airborne hint fits the frequency they are on. Every
hint ends with the escape reminder *"Say reset to start over, or cancel to undo
a clearance."* (see §3b).

---

## 3b. Escape hatches (never get stuck)

A rules-based state machine can trap a pilot: if a call is mis-heard, or the
pilot does the wrong thing, they can end up in a phase where the bot no longer
understands them. So there are three explicit ways out, valid on **every
controller frequency** (Ground, Tower, Control) and in **every phase**. Like
every other call, they are **addressed to a callsign** — the bot ignores a
transmission with no callsign, so always say who you are:

| Pilot says | Effect | Reply |
| --- | --- | --- |
| **"Colt 1, reset"** (also "restart", "start over", "new flight") | Full reset to the default `Idle` state — clears phase, gates, and flags | "Colt 1, Tower, state reset. Contact Ground on channel 6 when ready." |
| **"Colt 1, cancel"** (also "disregard", "scratch that"; "abort" accepted) | Cancels the current clearance and **steps back one phase** | "Colt 1, Tower, clearance cancelled." |
| **"Colt 1, say again"** (also "repeat", "come again") | Replays the **last clearance** from the agency you are talking to. Never another agency's, and never an old takeoff clearance. | the previous reply, verbatim |

`cancel` is the standard ATC word for withdrawing a clearance ("cancel"), so it
reads like real phraseology; `abort` is accepted as a pilot synonym. It steps
back along the flow, so it doubles as the natural "undo":

| Current phase | After `cancel` |
| --- | --- |
| Clearance / Taxi | Idle |
| Holding | Taxi |
| Line-up / Departure | Holding |
| Inbound | Airborne |
| Landing | Inbound (i.e. go around) |

`reset` is the blunt instrument (back to square one); `cancel` is the surgical
one (undo the last step). Both are **trainer aids** — a real controller would
not say "state reset", but in a trainer it is better to be unstuck than stuck.

> Design note: the escape words are matched **before** the controller handlers,
> so they work regardless of which frequency the pilot is on or what phase they
> are in. `say again` is also the natural response to a missed readback, so it
> replays the last clearance rather than the generic "say again" prompt.

---

## 3c. Trainer commands (any frequency)

Some aids are not ATC phraseology at all, so they live behind a **`trainer`**
keyword — a namespace that can never be confused with a clearance. Like the
escape hatches, they work on **every controller frequency** and in **every
phase**, and are **per pilot** (each pilot controls their own) — except the
**trainer mode**, which is **global** (one bot persona for the whole server:
a mixed strict/relaxed trainer would be confusing on broadcast radio).

| Pilot says | Effect | Reply |
| --- | --- | --- |
| **"Trainer, Colt 1, help"** | A short, state-aware hint for the current phase (see §3a) | "Colt 1, Apollo suggests: …" |
| **"Trainer, Colt 1, echo on"** | Echo this pilot's radio exchanges (what the bot understood + the reply) into their **in-game DCS message feed** | "Colt 1, Tower, trainer echo on. I will echo our exchanges to your in-game message feed." |
| **"Trainer, Colt 1, echo off"** | Stop the echo | "Colt 1, Tower, trainer echo off." |
| **"Trainer, Colt 1, volume 0.3"** | Set the ATC voice output volume (0–1, clamped) for the rest of the session | "Colt 1, Tower, trainer volume set to 0.30." |
| **"Trainer, Colt 1, coach mode"** / **"teaching mode"** | The teaching persona (the **default**): wording suggestions are spoken when a call is poorly phrased | "Colt 1, Tower, trainer coach mode. I will suggest the better call when your wording is off." |
| **"Trainer, Colt 1, casual mode"** | Relaxed persona for casual flying: no wording comments — just ATC | "Colt 1, Tower, trainer casual mode. Relaxed: I will not comment on wording." |

With no callsign ("Trainer, echo on") the bot uses the known speaker's callsign.

This is the voice-controlled version of the operator's `--debug` mirror: instead
of the operator restarting the bot with `--debug`, a pilot can turn the mirror on
for themselves mid-flight. It is a **read-only side channel** — it never feeds
the brain or changes any phase. `--debug` still forces the mirror on for
everyone (and adds the verbose `DBG` log).

> Design note: the `trainer` keyword is matched **before** everything else in
> `_dispatch`, so a trainer command can never be mistaken for a clearance. An
> unrecognised trainer command gets a short usage hint rather than "say again".
>
> Trainer mode design note: **readback values and other clearance semantics are
> checked identically in both modes** — the mode only governs how the trainer
> *comments on wording* (coach suggests the better call; casual is silent).
> There is deliberately no in-flight "strict" that blocks a fumbled call: same
> **never-block** rule as everywhere else, and the strictness lives in the
> post-flight debrief scoring instead.

### 3c-1. Wording coach (log-only, coach mode only)

A **coach** post-step recognizes a handful of demonstrated *wording* habits
(`atc/coach.py` — pure regex, no intent work: the call is handled exactly as
before, and the coach never touches the radio). When one fires, the ATC voice
stays silent and the pilot gets a **direct in-game message** to their own feed:

| Pilot says (on the radio) | Radio reply | In-game feed (that pilot only) |
| --- | --- | --- |
| "give me taxi" / "I need taxi" | the normal taxi clearance | "Apollo suggests: requesting taxi." |
| "ready for takeoff" | normal line-up/takeoff flow | "Apollo suggests: ready for departure." |
| a readback that **begins** with their callsign ("Colt 1, cleared taxi…") | normal (silent or "readback correct") | "Apollo suggests: a readback ends with your callsign — there is none before it." |

Notes are one-shot (expire with the transmission they were for), never replayed
by `say again`, and never stack on a readback correction. Coach mode is the
default; in casual mode nothing fires. The
teaching target is always the canonical pilot call from the MA SOP dialogs —
the same wording the kneeboard cards train.

The note is also saved **in the debrief**: as a `coach` entry in the chatter
log pinned to the pilot's trail (map: purple "COACH" dot, `commColor`),
filtered into THAT pilot's per-spawn debrief file — so the post-flight review
shows what was taught and where on the path it happened. The radio traffic of
everyone else is untouched.

---

## 4. Distance-aware inbound handling

When the pilot calls inbound, the reply depends on the aircraft's live position
relative to the CTR (from the state bridge):

| Position | Tower replies |
| --- | --- |
| **Outside** the CTR | "Colt 1, Tower, roger, report entering the control zone, runway 25 active." |
| **Inside** the CTR | "Colt 1, Tower, radar contact 4 miles north of Kutaisi, cleared control zone entry, join left downwind runway 25." |
| Position unknown (no state bridge) | "Colt 1, Tower, wind calm, runway 25, cleared to land." |

The position phrase uses distance + 8-point compass from the airfield
(e.g. "4 miles north").

---

## 4a. Position cross-check (trainer: challenge bad reports)

A real controller does not blindly trust a position report — they cross-check it
against what they can see. The bot does the same using the live track: when a
pilot claims a position the radar does not support, the bot **challenges** it
and **does not advance the pilot's state** (so no clearance is issued on a false
report).

| Pilot claims | Bot checks (live track) | If it does not match |
| --- | --- | --- |
| "holding short runway 25" | at the threshold **or any named holding position** (P1–P4) | "…negative. I show you on the ground. Confirm your position." |
| "ready for departure" | at the threshold or any named holding position | "…negative. I show you 3 miles north of Kutaisi. Confirm your position." |
| "on final" | on the final approach wedge | "…negative. I show you 3 miles north of Kutaisi. Confirm your position." |
| "entry west" / "at the entry" (Control) | within 5 NM of the named/assigned entry gate | "…negative. I show you 30 miles north of Kutaisi. Confirm your position." (and **not** handed to Tower) |

The challenge uses the pilot's **actual** position (distance + compass, or "on
the ground" when very close), so the trainee learns to report correctly. The
wording is the `position_challenge` template in `phraseology.json`. Because a
challenge does **not** advance the pilot's state, it always ends with the escape
reminder (*"Say reset to start over, or cancel to undo a clearance."*) so a
pilot whose report is rejected can never get stuck.

**Holding positions (P1–P4).** The MA aerodrome chart names four runway holding
positions, and the bot knows where they are (`airspace.json` → `holding_points`):

| Point | Name | Lat, lon |
| --- | --- | --- |
| P1 | Holding C | 42.17912, 42.48922 |
| P2 | Holding B | 42.17705, 42.47302 |
| P3 | Holding A/N | 42.17923, 42.46583 |
| P4 | Holding S/W | 42.17232, 42.46738 |

When a pilot reports holding short, the bot hands them to Tower, matching the
Master Arms kneeboard: *"Colt 1, Ground, contact Tower on channel 7."* A report
is accepted if the aircraft is at the threshold **or** at any holding point
(`Airfield.is_holding_short`), so holding at B/A/N/S/W is not wrongly
challenged. (The holding position is still cross-checked — a pilot not actually
at a holding point is challenged — but it is not named in the reply, because the
kneeboard dialog does not name it.)

**Check areas on the map.** The map draws the areas the bot actually checks,
derived from the **same parameters** the brain uses (so the map cannot drift
from the logic):

- **Holding** (amber dashed circles): the threshold (0.6 NM) plus each named
  holding point (0.2 NM) — exactly where a "holding short" report is accepted.
- **Final approach** (blue dashed wedge): 12 NM from the threshold, ±40° of the
  runway centreline — exactly where `is_on_final` is true.
- **Runway corridor** (red dashed rectangle): the occupancy corridor
  (`runway_occupied`) — the full runway length plus a margin at both ends.
- **Line-up** (purple dashed rectangle, one per runway): the corridor at the
  threshold end where the aircraft counts as lined up (`is_lined_up`) — on the
  centreline, at the threshold, pointing down the runway. The takeoff clearance
  is issued here, once the pilot has read back "line up and wait" and taxied on.
  It deliberately does **not** cover the holding points, which sit beside the
  runway.

**Graceful without the bridge:** if there is no live state (no state bridge, or
the pilot is not found), the bot falls back to trusting the report — the trainer
still works offline.

---

## 4b. Bearing and distance (trainer aid)

To help find the CTR entry/exit points, a pilot can **request bearing and
distance**: *"<callsign> request bearing and distance [to Entry East]"*. This is
real phraseology (used especially in military/GCA control). The bot replies with
a **bearing and distance** from the pilot's live position to the named gate. If
no gate is named it points at the gate that sets up the landing — the pilot's
**cleared entry** if one has been approved, else the **best entry** for the
runway (see §11).

> "Colt 1, Control, bearing 014, distance 32 miles to Entry East."

DCS-style synonyms ("directions", "where is…") are also accepted, as is
**"azimuth"** (a synonym for bearing), but the reply uses the standard
*"bearing X, distance Y"* format. Naming a CTR gate is an **addition beyond the
Master Arms SOP** (a training aid). Without a live position the bot replies
*"unable, no radar contact."* Wording lives in the `directions_*` templates in
`phraseology.json`.

## 4c. Requesting an entry (pilot's choice)

A pilot may **ask for a specific entry**: *"Control, Colt 1, request Entry
North."* Control **approves** it (*"…approved, turn left heading 020 to join via
Entry North"*) and **remembers the gate in the pilot's state**, so the join, the
descent readback and the map trail all use it. A later inbound call keeps the
approved gate rather than resetting to the best entry. A bare directional
*position* report ("inbound 35 miles north") is **not** a request — only an
explicit request verb changes the gate.

---

## 4d. Vectors (approach vector, real phraseology)

*"<callsign> request vectors [for runway 25]"* gives a real **approach vector**:

> "Colt 1, Control, fly heading 018, vectors for runway 25."

The heading is the bearing from the pilot's live position to a point on the
**extended centreline** (10 NM before the threshold), so the pilot can intercept
the approach — the classic *"090 for 25"* call. The runway can be named in the
call; otherwise the active runway is used. Without a live position the bot
replies *"unable, no radar contact."* Template: `vectors` in `phraseology.json`.

A **request for a heading** ("request heading to the field", "requesting
heading") is the same aid — it is matched by a request verb, so it is never
mistaken for a readback of the join clearance ("turn right heading 150").

> Note: this is distinct from §4b — **vectors** = headings to intercept the
> approach; **bearing and distance** = where a point is.

---

## 5. Per-pilot state machine

Each callsign has an independent state, so the bot handles multiple aircraft in
multiplayer. States and transitions:

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Clearance: ready to copy clearance
    Clearance --> Taxi: request taxi
    Taxi --> Holding: hold short
    Taxi --> Lineup: ready for departure
    Holding --> Lineup: ready for departure
    Lineup --> Departure: line-up readback
    Departure --> Airborne: (leaves CTR)
    Airborne --> Inbound: calls inbound
    Inbound --> Landing: cleared to land
    Landing --> Idle: (on the ground)
```

| State | Meaning |
| --- | --- |
| `Idle` | On the ground, no clearance yet |
| `Clearance` | Departure clearance issued, awaiting readback |
| `Taxi` | Cleared to taxi to the runway |
| `Holding` | Holding short of the runway |
| `Lineup` | Cleared to line up and wait, awaiting readback |
| `Departure` | Cleared for takeoff |
| `Airborne` | Departed, outside the CTR |
| `Inbound` | Called inbound, cleared into the CTR |
| `Landing` | Cleared to land |

Each `PilotState` also tracks `cleared_inbound` (used to decide whether a CTR
entry is announced, see §6), `cleared_landing`, `descend_issued` (so Control
only issues the descent to 1500 ft once, see §11), `go_around_issued` (so a
go-around is only called once per approach, see §7), and `formation` (the
flight size, learned from a "two-ship Hornets" / "4-ship" call — see §5a).

---

## 5a. Formation size (multi-ship)

The bot **learns the flight size** from a position/formation call — "two-ship
Hornets", "4-ship Adder11", "single ship" — and remembers it per callsign, so
controllers can address the flight correctly. Master Arms controllers prefix the
overhead-break and landing clearances with the size ("2-ship Adder11, cleared
for the left overhead break"), and the bot now does the same.

| Pilot says | Bot records | Later clearance |
| --- | --- | --- |
| "…two-ship Hornets on Ramp South" | `formation = 2` | "2-ship Colt 1, cleared for left overhead break runway 25." |
| "…4-ship Hornets inbound" | `formation = 4` | "4-ship Colt 1, wind calm, runway 25, cleared to land." |
| (nothing said) | `formation = 0` | "Colt 1, wind calm, runway 25, cleared to land." (no prefix) |

Only a call that actually states a size updates it, so a later routine call does
not clobber it. A single ship (or a flight that never stated its size) gets no
prefix — the callsign alone.

---

## 6. CTR boundary monitoring

A background thread polls live positions every 2 seconds and tracks each
aircraft's inside/outside state (`atc/ctr.py`). On a boundary crossing:

| Event | Condition | Action |
| --- | --- | --- |
| `ENTERED_CTR` | Aircraft enters the CTR **without** having called inbound | Broadcast on the **working frequency** (last agency the pilot talked to; Tower if never checked in): "Colt 1, Control, you are entering controlled airspace without clearance. Squawk 4201 and state intentions." |
| `ENTERED_CTR` | Aircraft had called inbound | No action (already cleared) |
| `EXITED_CTR` | Aircraft leaves the CTR | No action (currently) |

Real ATC: Tower owns the CTR and would call on Tower (or Guard 121.5). In this
trainer there is one radio and no Guard, so an unsolicited Tower-only call
never reaches a pilot still on Control. Go-around, altitude-bust, runway
incursion, and the TopGun sting use the same working-frequency rule. SOP
handoffs (Tower→Control, Control→Stingray, Tower→Ground) stay on the issuing
agency.

The CTR is defined in `airspace.json` as a polygon (Kutaisi) or a radius around
the airfield, with a ceiling in feet AGL. Kutaisi: surface to 1500 ft AGL.

---

## 7. Runway occupancy and go-around

The bot detects when the runway is occupied — by another player, an AI aircraft,
or ground traffic — and warns an aircraft on final.

| Condition | Tower action |
| --- | --- |
| Aircraft on final, runway occupied | "Colt 1, Tower, go around, runway 25 is occupied." |
| Aircraft on final, runway clear | (no call; the landing clearance stands) |

Detection:
1. **Runway occupancy** (`Airfield.runway_occupied`): any unit within a corridor
   around the runway centreline (the full runway length plus a 0.25 NM margin at
   **both** ends, ±0.02 NM — the real runway half-width) and below 500 ft AGL.
   The aircraft being cleared is excluded so it does not count itself. The
   corridor is deliberately narrow: a wider one would swallow the parallel
   taxiway holding positions (P1/P2 are only ~50 m from the centreline) and
   wrongly block landing for a pilot holding short.
   For **sequencing** (line-up / landing), the unit must also be *between the
   two thresholds* (`on_runway=True`), so a pilot **holding short** — just
   before the threshold, inside the overrun margin — does not count as
   occupying the runway and block another aircraft. The go-around check keeps
   the wider margin (an aircraft rolling out past the far threshold still
   counts).
2. **Final approach** (`Airfield.is_on_final`): within 12 NM of the threshold,
   with both the bearing-to-threshold and the aircraft heading aligned with the
   runway within 40°.
3. The go-around fires **once per approach** (reset when the aircraft is no
   longer on final).

Runway heading is computed from the actual threshold-to-threshold bearing when
both runway ends are defined in `airspace.json` (accurate), falling back to the
runway number otherwise.

**Wind-based runway.** The active runway follows the wind (see §10). It does not
change while anyone is taxiing out, departing, or in the pattern for the old one,
for at most 15 minutes (`brain.change_runway`). The bot
calls `Airfield.set_active_runway()` whenever the weather refreshes, so the
final-approach, occupancy and go-around checks use the **same** runway (07 or
25) as the clearances and the ATIS. Without this the checks would keep using the
configured runway even when the wind had shifted.

> Status: **implemented** (`brain.check_final`, `airspace.runway_occupied`,
> `airspace.is_on_final`).

### Automatic monitoring (2-second poll)

**Trainer variation from the fixed Angels 15 MA sample:** departure climb targets
cycle round-robin through Angels 12–18. The target is stored per flight, and
Control's Stingray handoff uses that same target (with a 500 ft radar tolerance).
The examples below use Angels 15 as one possible assignment.

A background thread polls live positions every 2 seconds (`Monitor.tick` in
`atc/monitor.py`) and issues **unprompted** calls — the things a controller would notice without
being asked. Each fires **once per event** and re-arms when the condition clears.

| Check | Condition | Call |
| --- | --- | --- |
| **CTR entry** | Enters the CTR without having called inbound | "…entering controlled airspace without clearance. Squawk 4201 and state intentions." |
| **Go-around** | On final and the runway is occupied | "…go around, runway 25 is occupied." |
| **Rejoin** | Flew away from an approach without a word (silent for about 12 s first, said once, not after a cleared touch-and-go) | "…rejoin left downwind for runway 25." |
| **Altitude bust** | Above the CTR ceiling while still under Tower/Ground control (not handed to Control) | "…you are leaving the control zone, contact Control on channel 8." |
| **Runway incursion** | On the runway (below 50 ft) without a takeoff/landing clearance | "…you are on the runway without clearance, vacate immediately." |
| **Departure handoff** | A departure is past the runway (Tower phase) | "…contact Control on channel 8." (Tower initiates, unprompted — the pilot need not report "airborne") |
| **Departure climb** | A departure that checked in with Control while still inside the CTR has now left the zone | "…radar contact, climb to Angels {assigned 12–18}." (Control watches on radar; no report needed) |
| **Stingray handoff** | A departure that has reached its assigned climb target | "…contact Stingray on channel 3." (Stingray is a real controller — see §11) |

**Deviations** (`deviations.py`). When a pilot does something else than cleared,
the controller says so once, not on top of another call:

| Deviation | Call |
| --- | --- |
| Took off without a clearance | "…you took off without clearance…", then the normal departure |
| High ground ahead on the way home (at most twice) | "…terrain ahead, climb to 6000 feet immediately." |
| Flies to another entry than assigned | "…you were assigned Entry East. Continue, report runway in sight." |
| A climb or descent does not begin within 75 s | "…I show you at 1400 feet, climb to Angels 12." |
| 50 kt over the speed limit of the control zone | the limit |
| Much too high for the break or the landing | is not cleared, and told why |

**Wrong readbacks** (`wrong_readbacks.py`). A readback that plainly states
another value, or claims a clearance nobody gave, is corrected: "negative, hold
short runway 25". Something left out or garbled is never treated as wrong.

**Misheard words.** The bot listens generously: it hears what the pilot most
likely said. `hearing.py` repairs a word when the words around it leave no doubt
("run way in fight", "string ray on three", "ready to coffee clearance").
Figures of a position that ran together are settled by radar: "bullseye 04440"
is 040 for 40 when that is where the aircraft is. If no reading fits, nothing is
guessed.

People see the call **as the bot understood it**: in the radio log, the map and its
debriefs, the debug page and `echo on` (`brain.understood`). "Cold one, marking goes
266, 4, 41" reads "Colt 1, marking Bulls 266 for 41". What was not understood stays
as it was heard. The debrief file keeps both: `text` is what speech recognition
wrote, which `cases.py` replays, and `understood` is what people read. The bot's own
log shows both when they differ.

One word such as "inbound", "entry" or "base" does not turn a
departing aircraft into an arrival. A first call to Control from more than 20 NM
out, flying towards the field, is an arrival also without the word "inbound".

**Formations.** A flight is one unit, and the lead talks for it. Radar tells who
is flying with the lead (`formation.py`); a wingman who is parked, or 40 miles
off, is not covered.

| | The flight can | ATC |
| --- | --- | --- |
| Takeoff | roll together, or line up together and roll one by one | The clearance of the lead is for everybody at the runway, for 5 minutes |
| On the way | join up, also faster than 300 knots | No speed, altitude or zone warnings for a wingman beside the lead |
| Overhead break | land in formation, or break with any gap | The break and landing clearances ("3-ship Colt 1-1 ...") are for all |
| After landing | roll out behind each other | Only the lead is told to vacate and contact Ground |

Nobody goes around because of their own wingman or lead: the flight keeps its
own separation. Somebody else on the runway still sends them around. After a
go-around or a touch-and-go they are still one flight: see "The circuit" below.

In a four-ship only two line up (MA Takeoff Procedures); #3 and #4 queue on the
taxiway and roll about 10 seconds apart. The runway stays theirs until the last
one has rolled, for 2 minutes at most: another flight hears "hold short runway
25, number 2 for departure", and an arrival "continue approach, traffic
departing".

A wingman who asks something gets an answer. A silent wingman without a known
callsign (a dynamic slot) is taken for one when the lead said "two-ship" or more
and they line up with the lead, or fly beside them for 10 seconds.

The altitude-bust check uses a **horizontal-only** containment test
(`ControlZone.contains_horizontal`) so an aircraft inside the CTR footprint but
above the ceiling is caught; pilots already talking to Control
(`Airborne`/`Inbound`/`Landing`) are exempt, since they are cleared above the
CTR. The incursion check exempts pilots in the `Lineup`/`Departure`/`Airborne`/
`Landing` phases, who are legitimately on the runway (a departing aircraft
climbing out over the runway corridor is not an incursion).

### The circuit: touch-and-go, go-around and flights

Radar decides when a clearance is used up; words only make it quicker. The same
rules hold for a single aircraft and for a flight.

1. The lead talks. The lead's clearance covers the wingmen flying along. A
   wingman may stay silent, and may always speak for themselves.
2. A clearance is for one approach. After a landing, a touch-and-go or a
   go-around it is used up, and the next approach needs a new one.
3. A touch-and-go can be asked for at any time from the break clearance to final.
   Runway free: "cleared touch and go". Busy: "roger, touch and go, continue
   approach" (or "continue approach, runway 25 is occupied"), and the clearance
   comes by itself when the runway is free.
4. Not asked for means a full stop. Ask again for each touch-and-go. A go-around
   does not use up the wish.
5. Stopping on a touch-and-go clearance, or a touch-and-go on a landing
   clearance, is fine. Tower follows what the aircraft does.
6. Going around: say "going around", or nothing. Climb, rejoin the same downwind
   and get a new clearance. "Going around" after touchdown means "on the go".
7. A flight stays a flight while they are within 3 miles of each other. The next
   clearance is "2-ship Echo 2-1" again.
8. When one lands and one flies on, Tower calls each by their own callsign, also
   without a word from them. Together again in the air, they are a flight again.
9. First to final is first, and a flight counts as one. Nobody goes around because
   of their own flight. For others on the runway the go-around comes only about a
   mile out.
10. A low approach is "unable": ask for a touch-and-go, or go around.
11. Flying away without a word: Tower says once "Echo 2-1, Tower, rejoin left
    downwind for runway 25." It asks nothing and needs no readback. A flight that
    goes around together gets one call, to the lead.
12. When the lead lands and others fly on, the lowest number still flying leads,
    and Tower counts only those in the air.

A silent wingman without a known callsign (a dynamic slot) cannot be called by
name, so Tower stays silent to them. Code: `_watch_approach`, `check_flew_away`,
`_send_around` and `_share_clearance` in `brain.py`. Tests: `tests/test_circuit.py`.

### Traffic sequencing (players + AI)

Nobody is lined up or cleared for takeoff while another flight is on the runway,
whether the pilot says "ready", reads back "line up and wait", or radar sees the
aircraft lined up. Members of the same flight do not block each other, so a
formation can take off together. `Colt 1-1` and `Colt 1-2` are one flight;
`Colt 2-1` is another, and is not covered by Colt 1's landing clearance.

The bot sequences clearances against **all live traffic** — players *and* AI
aircraft (`state.all_units()`), not just the pilot it is talking to. One rule
stands behind every line-up, takeoff and landing clearance
(`brain._runway_traffic`):

| Who has the runway | "ready for departure" | On final |
| --- | --- | --- |
| Nobody | "line up and wait runway 25." | "cleared to land." |
| Somebody is on it | "hold short, runway 25 is occupied." | "continue approach, runway 25 is occupied." |
| Somebody is in the last turn or on final | "hold short runway 25, traffic on final." | "number 2, traffic ahead on final, continue approach." |
| Somebody may line up, or asked first | "hold short runway 25, number 2 for departure." | "continue approach, traffic departing." |

"Line up and wait" that is not used within 2 minutes is taken back when somebody
else needs the runway. An aircraft without a clearance is sent around a mile out
when the runway is occupied, and half a mile out when somebody else has it. An
old clearance never comes back: "say again" repeats a takeoff clearance only on
the ground, and a landing clearance only before landing.

When DCS does not answer, the last known traffic counts for one minute
(`LastKnownTraffic`). The aircraft being cleared is excluded so it never blocks itself.
Without live traffic the bot trusts the pilot (offline behaviour unchanged).

**Callback when the runway clears.** A held pilot is not left hanging: once the
runway clears, the bot calls them back **unprompted** and issues the real next
clearance — no need to re-ask. It fires once (an idle pilot is not spammed) and
re-arms if they are held again:

| Held as | Clears to |
| --- | --- |
| "hold short, runway occupied" | "line up and wait runway 25" |
| "continue approach, traffic on the runway" | "cleared to land" |

This is standard real-world practice: the controller delivers the clearance
itself — there is no separate "the runway is now clear" phrase (`brain.
check_runway_clear`).

**Post-landing handoff to Ground.** Master Arms SOP (Mission Procedures §9):
*"after landing, tower will push you to the Ground channel."* The handoff
happens once the flight that was **cleared to land** is **on the ground and
rolling out** — so the pilot is already on Ground before vacating, and does not
report "vacated" to Tower. The rollout gate (on the runway **and** below ~60 kt)
means a **touch-and-go** (still fast) stays with Tower instead of being pushed to
Ground mid-runway. It fires once per landing and re-arms on the next approach
(go-around / touch-and-go). A pilot who reports "vacated" first still gets the
handoff (and the unprompted check then stays silent). A flight that was never
*cleared to land* (e.g. an overhead break) is not pushed
(`brain.check_landing_handoff`).

**No extra comms after the landing clearance.** Master Arms (Landing Procedures
§Comms): *"after the landing clearance (and your readback) there's generally no
need for additional comms."* So the bot stays **silent** after the pilot reads
back "cleared to land" — no "roger".

---

## 8. What the bot does NOT do (yet)

- Emergency squawks (7500, 7600, 7700) do nothing, and nobody is told to set a
  missing code. The "squawk 4201" line is canned.
- No sequencing of multiple arrivals (first-come, first-served).
- No IFR clearances, holds, or instrument approaches.
- No taxi route from live airfield data (routes are configured per airfield, see §9).
- No parking-spot assignment (Ground clears to a named ramp, not a specific spot).
- No RAMROD authentication on Stingray (the SOP challenge/response needs a
  prebriefed key — a mission-design decision, not a code one).

---

## 9. Configuration

`atc/airspace.json` holds per-airfield data. `defaults.terrain` names the
terrain file of the DCS map (`terrain_caucasus.json`). An airfield on another
map sets its own `"terrain"`, made with `scripts/make_terrain.py`; with `""` it
starts with flat ground and learns the terrain from DCS.

```json
{
  "airfields": {
    "Kutaisi": {
      "tower": "Kutaisi Tower",
      "frequency_mhz": 270.0,
      "active_runway": "25",
      "ctr": { "ceiling_ft_agl": 1500, "polygon": [[lat, lon], ...] },
      "runways": { "25": { "threshold": [lat, lon] } },
      "gates": { "East": [lat, lon], ... },
      "taxi_routes": { "25": { "Ramp South": "Sierra Echo", "Ramp North": "November Delta" },
                       "07": { "Ramp South": "Whiskey", "Ramp North": "November Alpha" } },
      "parking_routes": { "Ramp South": "Whiskey", "Ramp North": "Alpha November" },
      "parking_areas": { "Ramp West": [lat, lon], "Ramp North": [lat, lon],
                         "Ramp East": [lat, lon], "Ramp South": [lat, lon] },
      "holding_points": { "Holding C": [lat, lon], "Holding B": [lat, lon],
                          "Holding A/N": [lat, lon], "Holding S/W": [lat, lon] },
      "channels": { "ground": "6", "tower": "7", "control": "8" },
      "break_directions": { "25": "left", "07": "right" }
    }
  }
}
```

`break_directions` sets the **overhead-break direction per runway** (Master
Arms: at Kutaisi the break is flown on the south side — left for 25, right for
07). A runway not listed falls back to `default_break_direction` (default
`"left"`), so an airfield with no entry behaves as before.

Kutaisi CTR geometry is derived from the Master Arms community wiki
(https://wiki.masterarms.se/index.php/Airport_Procedures).

**Multiple airfields.** `airspace.json` holds any number of airfields; the bot
selects one with `--airfield <name>`. A CTR can be a **polygon** (Kutaisi) or a
**circle** (`ctr.reference` + `ctr.radius_nm`, e.g. Gudauta) — the circle is
handy when you have no chart outline. The dialog SOP is generic, so a new
airfield needs only config, not code.

**Adding an airfield.** `scripts/airfield.py <Airbase>` queries the live bridge
and prints an `airspace.json` stub: runway thresholds (derived from the DCS
runway centre + length), parking areas (clustered from DCS parking spots), a
circular CTR, default gates, and the **tower frequency** (from the terrain
`Radio.lua` UHF value; the shipped configs instead use the Master Arms common
UHF channel plan — Ch 7 Tower 270.000 — so every airfield shares one radio
setup). DCS
exposes **no taxiway names or holding positions**, so those are marked `TODO`
and must be filled from the aerodrome chart. Use `--merge` to write it into
`airspace.json`.

The default gates for a circular CTR are placed **on the CTR boundary** (at
`ctr.radius_nm`): two aligned with the **runway axis** (the departure exit and
the reciprocal entry) and two **abeam** (base/crosswind entry), each named by
its **compass** bearing from the field (`Southeast`, `Northwest`, …). So with no
chart you still get sensible `Exit Southeast` / `Entry Southeast` clearances.
Edit them to match the chart's printed entry points when you have one.

> Note: DCS reports the runway **centre** (the ARP), not the threshold. The
> generator derives thresholds from the runway number + length; verify against
> the chart (Gudauta's thresholds come from the Hoggit TERPS aerodrome chart).

**Taxi routes:** DCS exposes parking positions but **no taxiway names**, so
routes are configured per airfield as `taxi_routes`: `{runway: {ramp: route}}`.
The bot picks the route for the **active runway** and the **ramp nearest the
aircraft**, so the clearance follows both the wind and where you are parked:

| From | → 25 | → 07 |
| --- | --- | --- |
| Ramp South | Sierra Echo | Whiskey |
| Ramp North | November Delta | November Alpha |
| Ramp West | Alpha November Delta | Alpha |
| Ramp East | Echo | Sierra Whiskey |
| Stands N22–N58 | November Delta | November Alpha |
| Stands W17–W21 | Whiskey Sierra Echo | Whiskey |

The single stands (`stands`, read from the chart) decide which ramp an aircraft
belongs to: N57 is close to Ramp East, but across the runway from it, so it
counts as Ramp North. When no position is known, the ramp where the flight
started decides.

Post-landing, `parking_routes` gives the route from the runway to the nearest
ramp (e.g. Ramp South → Whiskey). Route names come from the Master Arms
aerodrome chart (taxiways Alpha/Bravo/Charlie/Delta/Echo/November/Sierra/
Whiskey). The map shows each ramp's routes in its tooltip.

`atc/phraseology.json` holds the **reply wording** as templates with
`{placeholders}` (`{callsign}`, `{tower}`, `{runway}`, `{wind}`, `{position}`,
`{taxi_route}`, `{downwind}`, `{squawk}`). Edit the wording here to match a
community's SOP without touching Python. The *logic* — which call triggers which
template, and the state machine — stays in `brain.py`.

```json
{
  "variables": { "wind": "calm", "taxi_route": "alpha", "downwind": "left" },
  "templates": {
    "taxi": "{callsign}, {tower}, taxi to runway {runway} via {taxi_route}, hold short of runway {runway}.",
    "takeoff": "{callsign}, {tower}, cleared for takeoff runway {runway}."
  }
}
```

> Design note: only the *words* are configurable, not the intent matching. Regex
> logic in JSON would be unreadable and untestable; keeping it in Python keeps
> the behaviour debuggable.

---

## 10. ATIS

The bot broadcasts ATIS on a **separate frequency** (Kutaisi: 270.500 MHz AM,
from `airspace.json`'s `atis_frequency_mhz`). It repeats every
`--atis-interval` seconds (default 60; `0` disables).

The broadcast is built from **live DCS weather** (the bridge's `weather` op) and
the airfield config:

- **Information letter** — NATO phonetic, derived from the **mission time of day**
  (DCS runs on mission time, not the host clock): the bridge reports
  `mission_time_s` (seconds since midnight), so 14:00 mission time → `Oscar`.
  Falls back to the host clock only if the bridge does not report it.
- **Active runway** — chosen from the wind: the runway whose heading is most
  into wind (highest headwind component). **Calm wind falls back to
  `default_runway`**, *not* `active_runway`: DCS's AI does not pick the runway by
  wind, it uses a terrain/mission default, so our calm-wind choice must match it
  or player and AI traffic would use opposite ends (e.g. Gudauta is 33 when calm,
  Kutaisi often 07). Both `active_runway` (last-resort fallback) and
  `default_runway` live in `airspace.json`.
- **QNH** — DCS stores it in mmHg; converted to inches of mercury (760 → 29.92).
- **Wind** — DCS stores it in m/s; ATIS and Tower/Ground speak **knots**
  (4 m/s → 8 kt). Calm below 0.5 m/s (~1 kt).
- **Weather** — CAVOK when visibility ≥ 10 km and cloud base ≥ 1500 m, else
  visibility and cloud base are read out.

Example broadcast:

> Kutaisi information Oscar. 25 in use. wind calm. QNH 29.92. CAVOK.
> Temperature 20. Advise on initial contact you have information Oscar.

Master Arms reference: ATIS is UHF channel 21 (270.x0, per-airfield); pilots
listen before contacting Ground and read back the active runway and QNH.

The **active runway and wind are shared with the tower**: the bot refreshes
weather every `--atis-interval` seconds and updates the brain, so taxi, takeoff
and landing clearances use the same runway the ATIS is advertising, and the
spoken wind matches the live weather (e.g. "wind 070 at 8").

The broadcast **repeats** every interval, so it is only written to the log /
map chatter on the **first broadcast** and whenever the **information letter
changes** — otherwise the log would be flooded with identical ATIS lines. (The
audio still plays every interval; only the logging is throttled.)

## 11. Controllers (Ground / Tower / Control / Stingray)

The bot answers on **four frequencies**, each mapped to a controller role. The
frequency a transmission arrives on selects the role, so the same callsign can
talk to Ground, then Tower, then Control, then Stingray without any manual
switching.

| Controller | Frequency (Kutaisi) | Handles |
|------------|--------------------|---------|
| **Ground** | 250.000 MHz (`ground_frequency_mhz`) | Clearance delivery, taxi, hold-short |
| **Tower** | 270.000 MHz (`frequency_mhz`) | Line-up, takeoff, overhead break, landing |
| **Control** | 257.000 MHz (`control_frequency_mhz`) | CTR entry, inbound routing via entry point |
| **Stingray** | 265.000 MHz (`stingray_frequency_mhz`) | AWACS: check-in, bullseye picture, tactical services in any order, RTB, handoff back to Control |

Frequencies and controller names come from `airspace.json`; CLI flags
`--ground-freq` / `--control-freq` / `--stingray-freq` override them (`0`
disables a role). Stingray is the Master Arms **package channel** (Ch 3,
Tactical 265.00) — the SOP's "contact Stingray on channel 3".

### Ground

- "Colt 1" (a bare callsign) → **flight check-in**: the controller stays
  **silent**. Master Arms SOP has the flight check in *as a flight* before
  addressing the agency: the lead says the flight callsign, and each wingman
  answers with their number ("2", "3", "4", in digits or words). A call that names
  the agency ("Ground, Colt 1") is answered normally. A readback still owed is
  asked for by the usual reminder. A single aircraft is answered (*"Colt 1,
  Tower."*).

  It is a flight when the lead said "two-ship" or more, when another member of it
  is online, or when the wingmen counted off: "two", "three" within 20 seconds of
  the lead's call on the same channel means a 3-ship. What the lead says wins, also
  "single ship". One gap: a wingman in a dynamic slot whom nobody knows yet. Then
  the very first "Colt 1" is answered, and after the first count no more.
- "Ground, Colt 1" → check-in: *"Colt 1, Ground."*
- "…on Ramp South" (no ATIS info) → *"Colt 1, Ground, weather is CAVOK.
  Wind 270, 2 knots, runway 25 in use, QNH 2992."* (Ground reads out the weather
  when the pilot has not listened to ATIS; with "information Charlie" the call
  is just *"runway 25 in use, QNH 2992"*)
- "ready to copy clearance" → departure clearance with an **exit point**:
  *"after departure Exit West, 1500 ft or below"*; a correct readback gets
  *"readback correct, advise when ready for taxi"*. The exit point is the gate
  that best matches the **departure direction** for the active runway (you fly
  the runway heading after takeoff), and the turn is computed from the runway
  heading to that gate — so 25 gives *Exit West* and 07 gives *Exit East* at
  Kutaisi. A gate roughly straight ahead (within 20°) drops the turn: *"after
  departure Exit East"*.
- "requesting taxi" / "ready to taxi" / "ready for start up" / "request
  pushback" → taxi clearance: *"cleared taxi Sierra Echo and hold short
  runway 25"*; a correct readback is **silent** (the next step is the hold-short
  report). The bot tolerates the common wordings — a pilot does not read the
  manual, and requiring the single canonical "requesting taxi" produced "say
  again" for perfectly normal phraseology.
- "holding short runway 25" → handoff: *"contact Tower on channel 7"*. Reporting
  the same thing on **Tower** (after switching early) is answered with the
  line-up, not "say again".
- "requesting taxi to parking" / "request parking" (after landing) → *"cleared
  taxi to Ramp North via Alpha November"* (named ramp, or the nearest one to the
  aircraft).
- "request taxi clearance" is the **taxi** clearance, not a second departure
  clearance — a request for clearance is only re-issued when it is about the
  departure clearance itself.

### Tower

- "Tower, Colt 1" / "Kutaisi Tower, Colt 1" → check-in: *"Colt 1, Tower."* (a
  bare check-in with no request is acknowledged by all three agencies; Tower had
  no acknowledgement at all before, so a pilot who had just been handed to Tower
  could not establish contact and every check-in got "say again").
- "ready for departure" → **line up and wait**: *"line up and wait runway 25"*.
  The pilot's readback (*"line up and wait 25"*) triggers the takeoff clearance:
  *"cleared for takeoff runway 25"* (the clearance itself is the
  acknowledgement — no "readback correct"). The **turnout** follows the
  departure exit gate (the same gate the Ground clearance named): a **right**
  turnout is spoken (*"right turnout, cleared for takeoff runway 25"*), a
  **left or right** turnout is spoken, and a straight-out departure is told
  *"fly runway heading"*. The exit is chosen once, at "ready
  to copy clearance", so Ground's exit and Tower's turnout always agree.
- "runway in sight" / "overhead break" / "initial" → overhead-break clearance.
  A correct readback is **silent** (same as takeoff/landing).
- "in the break" → **silent** position report (optional; MA: if other traffic).
- "turning final" → **silent** position report (optional; MA good practice).
- Skipping either call is fine: **"on final"** still gets the landing
  clearance. Neither call is a landing request; Tower does not "roger".
- "Entry East" (arrival check-in at the entry point) → *"report runway in
  sight"*.
- "inbound" / "on final" → distance-aware inbound reply (see §4). "on final"
  is the landing clearance.
- "runway vacated" / "rolling off runway 25" (after landing) → handoff:
  *"contact Ground on channel 6"*.

Pilots may address the field as **"Kutaisi Traffic"** (a common VFR call when
there is no live controller); the bot still recognises the callsign and answers
as Tower.

### Radio check

A pilot can test their setup with **"<callsign> radio check"** (also "how do
you read", "readability", "comm check"); the bot replies *"loud and clear"*.
This is real phraseology and works on any controller frequency.

### ATC online announcement

On startup the bot makes a **one-time** announcement on each controller
frequency — *"Tower ATC online."* — so a pilot tuning in knows the position is
manned. This is a **trainer convention**, not real phraseology (real controllers
never broadcast their arrival; pilots call them). Disable it with
`--no-announce`.

### Control

- "inbound" / "inbound for landing" / "RTB" / "returning to base" /
  "requesting recovery" → radar contact and routing to join via the
  **best entry** for the active runway: *"turn right heading 150 to join via
  Entry East"*. The heading **and the turn direction** are **computed** from the
  pilot's live position/heading to the entry point (not canned values): a pilot
  already pointing at the gate gets *"fly heading 150"* (no turn), matching real
  ATC (there is no "straight to" phrase). Without a live position the heading is
  omitted (*"join via Entry East"*). The entry point is the **common-sense
  straight-in one** — the gate on the approach side, i.e. whose bearing from
  the field is closest to the reciprocal of the landing direction
  (`Airfield.best_entry_gate`: Kutaisi 25 → Entry East, 07 → Entry West;
  Gudauta 33 → Entry Southeast). This is independent of where the pilot reports
  from, matching the Master Arms practice. The pilot's readback triggers the
  descent, **stepped by distance** to the entry gate (like a real controller,
  rather than dropping an arrival to the final altitude 35 miles out): far out
  → *"descend and maintain 5000 feet"*; within 15 NM of the entry → *"descend to
  1500 feet"*. After the far-out step-down, Control issues the final descent
  unprompted once the aircraft reaches the entry area (`check_arrival_descent`).
  Control waits for the readback of the join before the descent, but never for
  long: after 20 seconds without a radio call it says *"no further readback
  needed"* and gives the descent, also when the last call was a wrong readback,
  "say again" or something else.
  High ground on the straight line to the entry changes the altitudes: see
  **Terrain** below.
  An **inbound** call wins over the departure keywords, so *"inbound 35 miles
  north at Angels 12"* is routed as an arrival (not answered with a departure
  climb clearance).
- after Control assigns an entry with the inbound join instruction, entering
  its outward-facing lead-in zone while closing on the gate → automatic handoff
  to Tower: *"contact Tower on channel 7"*. The configurable zone defaults to
  a 200° sector with a 5 NM radius, centered on the assigned entry and
  extending away from the airfield. Crossing the entry arc and entering the CTR
  remain late fallbacks. Descent issuance/readback and reaching 1500 ft do not
  gate the transfer. A valid entry/final report or explicit request can ask for
  an earlier handoff. A pending handoff does not change the active agency until
  the pilot checks in on Tower.
- "airborne" / "climbing" / "at 1500 ft" / "checking in" / "request climb" /
  "ready to climb" (departure check-in) →
  *"radar contact, climb to the assigned Angels level (12–18)"*. If the pilot checks in while **still
  inside the CTR** (below the ceiling), Control does **not** clear them up
  through the zone — Tower owns it up to the ceiling — and instead guides them:
  *"roger, remain below 1500 ft until clear of the control zone via Exit
  West"*. (Real Control would tell the pilot they are still with Tower; as a
  trainer we name the exit and the altitude so the pilot learns the boundary.)
  Control then **watches on radar** and issues the climb itself as soon as the
  aircraft leaves the zone (`check_departure_climb`, from the 2 s monitor) — the
  pilot does **not** have to report again.
- "on final" / "runway in sight" / "overhead" / "request landing" → handoff to
  Tower: *"contact Tower on channel 7"*. A `Landing` flight (already handed to
  Tower) gets the same handoff repeated rather than a new join — this is what
  stops an arrival ping-ponging between Control and Tower, and it means a pilot
  who missed the first handoff is never stranded.
- "request landing" is deliberately treated as the handoff, not a clearance: it
  is a request to be passed on. Before, it was met with "say again", which left
  the pilot stuck on Control.
- A fighter-to-fighter **picture call** ("marking bull", "077 for 41") is
  acknowledged with "roger" rather than "say again". Stingray is a real
  controller now (see below), but a picture call on Control is still just
  acknowledged.
- A pilot **requesting** a channel ("request channel change", "request
  Stingray") is answered with the appropriate channel — Stingray for an airborne
  departure, Tower for an arrival. A frequency request is never answered with
  silence or "say again".

#### Terrain

Assigned altitudes follow the ground (`atc/terrain.py`). Over low ground, such
as the usual arrival from the east to runway 25, nothing changes from the SOP.

| Situation | Call |
| --- | --- |
| Step-down with high ground ahead: 1000 ft above the highest point on the way, rounded up, never below 5000 | "descend and maintain 9000 feet due to terrain." |
| Behind the peaks, when at least 3000 ft lower is safe | "descend and maintain 5000 feet." |
| The ground ahead is below 1000 ft | "descend to 1500 feet." |
| Still high ground 7 NM from the entry | "descend to 1500 feet when clear of high terrain." |
| Clearance through an exit with ground above 3000 ft within 10 NM (Kutaisi South and North) | "…Exit South, 1500 ft or below. High terrain beyond the exit, expect immediate climb." |
| Tower's handoff at such an exit | "high terrain ahead, climb when clear of the zone, contact Control on channel 8." |

All altitudes are whole thousands. Over terrain each flight gets its own level:
a step or climb that another flight already has moves up 1000 ft. The SOP
altitudes 5000 and 1500 are the same for everyone, as before.

The climb level and the altitude of a training task are raised when the ground
needs it. Control assumes a straight line to the entry; a pilot who flies
another way must look out for terrain.

The heights come from the terrain file of the DCS map (§9). When the bot starts
it also reads the game's own ground within 50 NM through the state bridge, and
keeps the higher value. The log says `Terrain: read from DCS`. An older bridge
cannot do this; the file is then used alone. Deploy the new one with
`./scripts/dcs.sh bridge`.

### Stingray (AWACS)

The tactical leg, from Master Arms SOP (kneeboard page 3). Control hands the
climbed departure over (*"contact Stingray on channel 3"*); Stingray then runs
the package channel.

**Outbound and inbound are a script; Stingray is a service.** Between Control's
handoff to Stingray and the call to go home, the pilot asks for what they need,
in any order. The SOP calls below still get their SOP answers, but none of them
is required before another: a request is a check-in too.

| Pilot says (examples) | Stingray answers |
| --- | --- |
| "picture" / "any bandits in the area" | The three nearest enemy groups: "2 groups. Bulls 026 for 62, Angels 22, 2 aircraft. …", or "picture clean" |
| "bogey dope" / "snap" / "vector to nearest bandit" | The nearest enemy group from the pilot: "bearing 347, 40 miles, Angels 22, hot, 2 aircraft" (hot, flanking, beaming or cold) |
| "declare, Bulls 065 for 40" | "hostile", "friendly", "neutral", "furball" (both sides) or "clean", within 5 NM of the position. Without "Bulls", the bearing is from the pilot. |
| "vector to home plate" / "how far to base" | "Kutaisi, heading 256, 36 miles". This does not start the RTB. |
| "vectors for Entry East" | "Entry East, heading 259, 28 miles". This does not start the RTB either. |
| "vector to tanker" / "vectors for fuel" / "need gas" / "need fuel" / "request refueling" | The nearest friendly tanker **the aircraft can use**: "Texaco 2, heading 027, 23 miles, Angels 16, TACAN 102 Yankee, channel 20", or "no boom tanker on radar" |
| "vector to Arco 1" / "where is Shell 3" | That tanker, whatever the aircraft. "boom" or "basket" is added when it does not fit. |
| "request channel 20" / "request push to tanker" | "approved, Texaco 2 on channel 20." |
| "channel 20, push" / "switching to tanker" | *(silent)*, see *Tankers* below |
| "where is Colt 2" / "where's my wingman" | Heading, distance and Angels to that aircraft |
| "on station", "fuel state 6.5", "splash one", "heading to Bulls 090 for 30" | "roger" |
| "fox three", "rifle", "magnum", "pitbull", "defending", "missile inbound", "tally", "no joy", "going hot" … | *(silent: talk within the flight)* |
| "bogey, Bulls 030 for 40" / "bogey, 2 o'clock" / "contact 347 for 40" | "hostile", "friendly", "neutral", "furball" or "clean", as for "declare" |
| "spiked" / "spiked 030" | Whose radar it can be: "spike is hostile, bearing 347, 40 miles …", "friendly on that bearing", or "no aircraft on that bearing, possible ground threat" |
| "bandit on my six" | Bearing, range, Angels and aspect of the nearest enemy group |
| "I'm hit" | "copy hit. Kutaisi, heading 256, 36 miles." |
| "ejecting" | "copy, marking your position." |
| "cleared to engage?" | "follow the briefed rules of engagement. …" |
| *(nothing)* | "threat, bearing 007, 35 miles, Angels 22, hot, 2 aircraft": once for an enemy group within 35 NM that comes at the pilot (15 NM whatever its heading), not to a pilot who is fighting |
| "ingressing", "at the IP", "on target", "commencing bombing run", "mission complete", "entering the range", "on the boom", "off the tanker", "ops normal", "two bombs remaining", "holding at Romeo 82", "convoy spotted", "BDA, two tanks destroyed" | "roger" (silent for a pilot who is fighting) |
| "ground targets at Bulls 090 for 30" | "roger": it is not the pilot's own position |
| "abort" / "aborting" / "aborting the attack" | "roger" when out with Stingray: the attack is off, the flight goes on. An active training task is cancelled. ("cancel" still cancels, as on every frequency.) |
| "request Angels 20" / "request higher" / "request another pass" | "approved". Not during a training task, which has its own altitude. |
| "we are lost" / "hydraulic failure" / "radar is out" / "request divert" | "Kutaisi, heading 256, 36 miles" |
| "where is bullseye" | "Bulls, heading 318, 10 miles" |
| "alpha check" | The pilot's own position from Bulls |
| "coming home" / "back to base" / "heading back" | "copy, RTB" |
| "cancel RTB" / "continuing mission" | "roger". A later RTB starts from the top. |
| "request CAP" / "request CAS" … | "unable CAP for now. Training tasking is available." |

**Tankers.** F-16, F-15E and F-4 get a boom tanker, the A-10 the slow one, and
Hornet, Tomcat, Harrier, Mirage and JF-17 a basket tanker. For any other type
Stingray gives the nearest and says "boom" or "basket". Name, position,
altitude and TACAN come from the unit in DCS (`TEXACO2 102Y (USAF)`). The
channels are the kneeboard's and stand in `tankers` in `atc/airspace.json`,
with which tanker is slow and which is only given by name (Shell 3, the
carrier's). Refueling itself is between the pilot and the DCS tanker.

A flight that pushes to a tanker's channel, with or without asking, is at the
tanker until it calls again. The lead's push counts for the wingmen. Meanwhile
Stingray makes no calls of its own to it (threats, end of a training task,
handoff to Control), because nobody would hear them. Any later call is back
with us, without a new check-in.

Stingray sees every aircraft in the air; there is no radar horizon or terrain
masking. Aircraft within 5 NM of each other are one group. Parked aircraft and
ground units are left out. Going home always wins: "splash one, RTB" is an RTB.
On another frequency, "picture", "bogey dope", "declare" and "snap" get "Ask
Stingray on channel 3", and the flight stays where it is. The parsing and
geometry are in `atc/tactical.py`, combat talk in `atc/combat.py`.

**Combat talk never moves a flight.** "Fox three" on Control or Tower (the wrong
radio) is ignored and changes nothing; only a pilot who is hit or ejects is
answered there. For 90 seconds after a combat call, words Stingray does not
understand are not answered with "say again", unless Stingray is called by name.

- **Check-in** (optional): *"Stingray, Adder11"* → *"Adder11, Stingray"*.
- **Bullseye picture**: *"Stingray, Adder11, bullseye 065 for 40, Angels 15, as
  fragged"* → *"Adder11, Stingray, radar contact"*. The call is **verified
  against the mission's own bullseye** (read from DCS via the bridge, blue
  coalition) when one is set. Bearing, range **and angels** are all checked. A
  call that is clearly off gets a coaching challenge — *"negative. I show you
  bullseye 072 for 38, angels 15. Confirm your position."* — and the flight
  continues (never a block, same rule as the position cross-check). Tolerance is
  ±15° / ±5 NM (or 10 % of a long range) / ±1 angel for the SOP report to
  Stingray, and ±20° / ±5 NM (or 15 %) for positions on Control and Tower.
  Figures the bot had to guess from a garbled call must fit within ±10° / ±3 NM,
  so a wrong position is never made right. A
  bearing the wrong way round (272 for 58 at 092) is taught, not refused:
  *"radar contact. I show you Bulls 092 for 58. Give the bearing from Bulls, not
  to it."* Angels is optional in the call (the SOP includes it, but
  a bearing/range report alone is valid). Without a mission bullseye the call is
  acknowledged without a position check.

  **A challenge never traps the pilot.** They can ignore it and ask to move on
  ("request Control", "bugout") — which is exactly what a trainee does — and the
  request is answered normally. The same holds for the position cross-check on
  Control and Tower: a challenge is coaching, never a gate.
  **Instrument bearing convention.** All bearing-style numbers spoken to the
  pilot (bullseye BRA — in both the verify and the coaching challenge — and
  every heading the bot assigns) are given in **cockpit/instrument units**, not
  geodesic truth, so what the pilot reads on the HSI always matches what the
  bot says. The conversion per airfield is configured in `airspace.json` as two
  separate pieces (see `Airfield.magnetic_variation_deg` /
  `Airfield.map_rotation_deg` in `airspace.py`):

    cockpit display = geodesic true − magnetic_variation − map_rotation

  - `magnetic_variation_deg` — real physics (local declination; Caucasus
    ≈ 7°E, the jet's TACAN page detects MVAR E 6°39').
  - `map_rotation_deg` — a DCS quirk, not physics: the F10 map image and its
    ruler's "T" field sit a few degrees off the world's true meridian (ED
    forum "Heading offset?": the ruler measures against the XYZ grid in a
    rotated view), and cockpit bullseye readouts / course dials inherit it.

  Kutaisi values were measured in the 2026-10-25 test flight: cockpit 056
  where geodesic truth is 070, HSI runway courses 068/248 where the drawn
  runway is 080.4/260.4 true — one offset (−13°) fitting all three readouts.
  Positions are NOT affected (the bridge's positions, the F10 clicked
  coordinates and `airspace.json` agree to the metre — the offset is a
  bearing-display convention only), and the bot's internal math, readback
  checks (text-level, so both sides stay in whatever units were spoken), and
  the web map stay in geodesic truth.
  Wind follows the same rule: the mission's weather wind is true, and both
  the spoken call and the map arrow state/draw true — consistent with each
  other and with the mission state, no conversion applied.
- **RTB**: *"Adder1 Miller Time, requesting RTB"* → *"copy, RTB"*. Every way a
  flight says "I am going home" is accepted, and **the reason is never
  questioned** — a trainer flight may be a strike, a fuel check, or just a pilot
  who wants to head back. Accepted: `Miller Time` (ordnance delivered), `Bingo`
  (fuel to return), `Joker` (fuel to head home), `Bugout` (leaving the
  engagement), `Winchester` (no ordnance), plus plain `RTB` / `requesting RTB` /
  `returning to base` / `recovering`.
- **Handoff back**: after an RTB call, Stingray automatically issues one
  *"contact Kutaisi Control on channel 8"* push at 50 NM from the airfield
  reference point (a midpoint in the SOP's usual 25–80 NM window). The push is
  not repeated by itself; a pilot who says RTB again, still on Stingray, gets it
  once more. A pilot can request Control at any time or check in directly if
  the push was missed. A push they did not follow is forgotten when they go on
  talking to Stingray. Control accepts that check-in and continues the inbound
  flow.
- **Check-in on Control after the RTB**: *"Kutaisi Control, Adder11"* →
  *"Adder11, Control."*, and the position call gets the turn: *"radar contact,
  turn left heading 150 to join via Entry East"*. The position may be from the
  field ("12 miles south", with or without "of Kutaisi") or from bullseye. A
  pilot who says no more gets the turn from radar after about 10 s, but Control
  never talks over a call that has begun. **The turn always goes before the
  descent.**
- **Positions always name their reference** when ATC speaks: *"I show you 11
  miles southeast of Kutaisi"*. A pilot who leaves it out ("11 miles southeast",
  "085 for 47") is tried against Kutaisi, the assigned entry and
  exit (outbound: the exit first) and Bulls (Bulls
  first on Stingray), and the first that fits the radar is taken: *"roger"*,
  or *"roger, 7 miles south of Entry East"* when it is not from the field. If none fits, ATC says where radar shows them.
- **A push is given again** by every agency when the pilot goes on talking on
  the old channel: *"contact Control on channel 8"* instead of "say again" or
  "roger", and after the answer to a question (*"wind calm. Contact Control on
  channel 8."*). A readback of the push and combat calls stay silent. A call that
  moves the flight on (such as "inbound" to Control) cancels the old push.
- **Two players in one group**: DCS lists such a group once for each of them.
  Every aircraft is counted once (`each_once` in `state_client.py`).
- **Two-seaters**: DCS names only the pilot of an aircraft. The other crew
  member is linked to it by the callsign they use, if exactly one aircraft on
  the server has it.
- **"Inbound Romeo 82", "inbound the range"** is on the way out: *"roger"*. So
  are "outbound to Romeo 82", "going to the range", "IP inbound" and
  "continuing outbound" on Stingray.
- **A readback without any words** (an open microphone, no voice) gets *"say
  again"* once from the controller waiting for it. Other empty calls stay
  unanswered.
- **Optional training task**: an airborne pilot may say *"request training
  tasking"* at any time. No position call is needed first. Kutaisi assigns a random point in the
  configured 20–40 NM annulus around the field, spoken as **Bulls bearing for
  range** from the mission Bullseye. The task uses that flight's already
  assigned Angels level. The monitor completes it after three consecutive
  two-second samples inside a 2 NM / ±500 ft cylinder. Stingray then says the
  task is complete; its circle disappears from the live map, and the pilot may
  continue free flying, request another task, or report RTB. Only active task
  circles appear live; task history is saved with the pilot's debrief and shown
  on replay. The configured annulus itself is not drawn. Targets are selected
  independently per flight; pilots remain responsible for visual SA around
  nearby traffic. A readback can come in parts: what was right does not have to
  be said again. For a minute after "no further readback needed" the rest is
  still taken as a readback, not as a position report.

**Not implemented yet:** RAMROD authentication (the two-letter challenge with
the in-between answer). The SOP has it, but it needs a prebriefed key, which is
a mission-design decision.

The bullseye is drawn on the live map and the viewer as a small blue
concentric-ring target, so a bullseye call can be checked by eye. It is saved
with the debrief, so a replay shows it too.

**Debug overlay.** Every bullseye picture call is also drawn: an amber arrow
from the bullseye along the *reported* bearing/range, and a magenta ring around
the aircraft's *actual* position at the tolerance radius. If the arrow tip lands
inside the ring, the reported position was good enough — readable at a glance
from the trail, without re-running the check. The actual position is the
aircraft's **key-up** position (captured from the bridge at transmission
start), not the parse-time one: Whisper takes seconds, and the aircraft has
moved on by the time the call text exists (the pilot read the instruments
while speaking). The arrow follows what the bot understood ("marking balls" is
Bulls); the readback of a training task gets none.

**Practising.** A pilot can fly around and make as many bullseye calls as they
like; each is checked on its own merits. An **air-start** can check in with
Stingray directly (no full departure needed), which is the quickest way to
practise the tactical leg.

### Handoffs

The bot issues the standard Master Arms handoffs as the flight progresses:

- Ground → Tower: *"contact Tower on channel 7"* (`contact_tower`).
- Tower → Control (departures): *"contact Control on channel 8"* — Tower
  initiates this **unprompted** once the aircraft is past the runway (MA SOP:
  "expect instructions to switch to control"); reporting "airborne" or
  "wheels up" also works (`contact_control`). The handoff is **radar-driven**:
  it is issued by the position monitor (`check_departure_handoff`, every ~2 s),
  so the pilot does **not** have to report "airborne" — the aircraft simply
  leaving the runway is enough. It is not a reply to a transmission.
- Stingray → Control (RTB): one automatic push at 50 NM after the pilot reports
  RTB. A direct Control check-in is accepted if the push is missed.
- Control → Tower (arrivals): automatically when a Control-checked-in inbound
  flight enters the outward-facing lead-in zone of its assigned entry while
  closing on it. The zone is armed by Control's join instruction and defaults
  to a 200° sector with a 5 NM radius. The entry arc and CTR boundary are late
  fallbacks. The aircraft need not have read back descent or reached 1500 ft.
  A valid entry/final report or explicit request on Control can also request an
  earlier handoff.
- Tower → Ground (after landing): *"contact Ground on channel 6"*
  (`contact_ground`).

The departure handoff also **coaches**: if the aircraft is not tracking its
assigned exit gate, the handoff is prefixed with *"note: you are not near Exit
West. Continue."* The handoff still happens (the note never blocks). The check
compares the assigned gate against the **nearest** gate, so it fires only when
the departure is genuinely heading for a different exit — measuring the raw gate
distance would fire on every departure, because the handoff happens seconds
after liftoff when the gate is still 5-8 NM away.

Entry/exit point names live in `airspace.json` (`gates`). The **radio preset
channel numbers** are per-airfield in `airspace.json` (`channels`:
`{ground, tower, control}`), because a preset is a property of the airfield's
radio plan; `phraseology.json` (`tower_channel`, `ground_channel`, `channel`)
holds the fallback used when an airfield does not define them.

### Worker threads

Each controller runs in its **own worker thread** with its own queue
(`atc/workers.py`). The SRS receive callback only enqueues a finished
transmission; the worker does the slow work (Whisper STT → brain → Piper TTS →
transmit). This means a slow transcription on Ground never blocks Tower.

All workers **share one `AtcBrain` and one `CtrTracker`**, guarded by a single
lock, so a pilot's state (phase, clearance, entry/exit gate) is consistent no
matter which controller they are talking to. Piper synthesis and the SRS
transmit queue are serialised with a separate lock.

### Voices

Each controller speaks with a **different Piper voice**, so Tower, Ground,
Control, Stingray and ATIS sound like different people:

| Controller | Default voice | Flag |
|------------|---------------|------|
| Tower | `en_US-amy-medium` | `--voice` |
| Ground | `en_US-ryan-medium` | `--ground-voice` |
| Control | `en_US-lessac-medium` | `--control-voice` |
| Stingray | `en_US-joe-medium` | `--stingray-voice` |
| ATIS | `en_GB-alan-medium` | `--atis-voice` |

Voices live in `atc/voices/` and are fetched with
`uv run python -m piper.download_voices --download-dir voices <name>`.

---

## 12. Complete flight walkthrough

A full example of a flight from cold start to shutdown, showing every pilot call
and the bot's reply. Frequencies (AM): **ATIS 270.500**, **Ground 250.000**,
**Tower 270.000**, **Control 257.000**. Callsign **Colt 1** (use your own).

### Departure

| # | Freq | Pilot says | Bot replies |
|---|------|-----------|-------------|
| 1 | ATIS | *(listen only)* | "Kutaisi information Oscar. 25 in use. wind calm. QNH 29.92. CAVOK. Temperature 20. Advise on initial contact you have information Oscar." |
| 2 | Ground | "Ground, Colt 1, two-ship Hornets on Ramp South with information Oscar." | "Colt 1, Ground, runway 25 in use, QNH 2992." |
| 3 | Ground | "Ground, Colt 1, ready to copy clearance." | "Colt 1, Ground, after departure Exit West, 1500 ft or below." |
| 4 | Ground | "After departure Exit West, 1500 ft or below, Colt 1." | "Colt 1, Ground, readback correct, advise when ready for taxi." |
| 5 | Ground | "Ground, Colt 1, requesting taxi." | "Colt 1, Ground, cleared taxi Sierra Echo and hold short runway 25." |
| 6 | Ground | "Cleared taxi Sierra Echo and hold short runway 25, Colt 1." | *(silent — next step is the hold-short report)* |
| 7 | Ground | "Colt 1, holding short runway 25." | "Colt 1, Ground, contact Tower on channel 7." |
| 8 | Tower | "Tower, Colt 1, at runway 25, ready for departure." | "Colt 1, Tower, line up and wait runway 25." |
| 9 | Tower | "Line up and wait 25, Colt 1." | *(silent)* — then, once you are lined up on the runway, "Colt 1, Tower, cleared for takeoff runway 25." |
| 10 | Tower | "Tower, Colt 1, airborne." *(or "wheels up")* | "Colt 1, Tower, contact Control on channel 8." |
| 11 | Control | "Control, Colt 1, at 1500 ft." | "Colt 1, Control, radar contact, climb to the assigned Angels level (12–18)." |
| 12 | Control | "Climbing to Angels [assigned level], Colt 1." | *(silent)* — then, once at that level, "Colt 1, Control, contact Stingray on channel 3." |

You are now clear of the CTR — the departure is complete. (Steps 2–7 are the
Ground phase; 8–10 Tower; 11–12 Control; 13+ Stingray (AWACS), where you check
in, give a bullseye picture, and later request RTB.)

### Arrival

| # | Freq | Pilot says | Bot replies |
|---|------|-----------|-------------|
| 1 | Control | "Kutaisi Control, Colt 1, inbound 35 miles north at Angels 12." | "Colt 1, Control, radar contact, turn right heading 150 to join via Entry East." (heading + turn computed; entry = best/straight-in gate for the runway) |
| 2 | Control | "150 to join via Entry East, Colt 1." | "Colt 1, Control, descend to 1500 feet." |
| 3 | Control | "Descend to 1500 feet, Colt 1." | *(silent)* — then, on entering the assigned entry's lead-in zone while inbound, "Colt 1, Control, contact Tower on channel 7." |
| 4 | Tower | "Tower, Colt 1, Entry North." | "Colt 1, Tower, report runway in sight." |
| 5 | Tower | "Tower, Colt 1, runway in sight." | "2-ship Colt 1, Tower, cleared for left overhead break runway 25." |
| 6 | Tower | "Tower, Colt 1, on final." | "Colt 1, Tower, wind calm, runway 25, cleared to land." |
| 7 | Tower | *(touch down — no call needed)* | "Colt 1, Tower, contact Ground on channel 6." (Tower pushes you to Ground **unprompted** once you are rolling out) |
| 8 | Ground | "Ground, Colt 1, rolling off runway 25, requesting taxi to parking." | "Colt 1, Ground, cleared taxi to Ramp North via Alpha November." |

You are now cleared to park — the flight is complete. (Steps 1–3 Control; 4–7
Tower; 8 Ground.)

### Trainer aids (any frequency)

| Pilot says | Bot replies |
|-----------|-------------|
| "Trainer, Colt 1, help." | "Colt 1, Apollo suggests: …" (state-aware hint, see §3a) |
| "Colt 1, reset." | "Colt 1, Tower, state reset. Contact Ground on channel 6 when ready." (see §3b) |
| "Colt 1, cancel." | "Colt 1, Tower, clearance cancelled." (steps back one phase, see §3b) |
| "Colt 1, say again." | replays the last clearance (see §3b) |
| "Trainer, Colt 1, echo on." | "Colt 1, Tower, trainer echo on. …" (echoes comms to the in-game feed, see §3c) |
| "Trainer, Colt 1, echo off." | "Colt 1, Tower, trainer echo off." (see §3c) |
| "Control, Colt 1, request bearing and distance to Entry East." | "Colt 1, Control, bearing 014, distance 32 miles to Entry East." |
| "Control, Colt 1, request azimuth to Entry East." | "Colt 1, Control, bearing 014, distance 32 miles to Entry East." (azimuth = bearing) |
| "Control, Colt 1, request directions to the field." | "…bearing …, distance …" to the **best/cleared entry** (see §4b) |
| "Control, Colt 1, request heading to the field." | "Colt 1, Control, fly heading 018, vectors for runway 25." (a heading *request* is a vector, not a readback) |
| "Control, Colt 1, request Entry North." | "Colt 1, Control, approved, turn left heading 020 to join via Entry North." (remembers the gate, see §4c) |
| "Control, Colt 1, request vectors for runway 25." | "Colt 1, Control, fly heading 018, vectors for runway 25." |

### Position cross-checks (trainer: the bot checks you)

If a report does not match your live position, the bot **challenges** it and does
**not** advance your state (see §4a):

| Pilot says (but is elsewhere) | Bot replies |
|-----------|-------------|
| "Colt 1, holding short runway 25." *(still on the ramp)* | "Colt 1, Ground, negative. I show you on the ground. Confirm your position." |
| "Tower, Colt 1, ready for departure." *(still on the taxiway)* | "Colt 1, Tower, negative. I show you 2 miles south of Kutaisi. Confirm your position." |
| "Tower, Colt 1, on final." *(not on final)* | "Colt 1, Tower, negative. I show you 3 miles north of Kutaisi. Confirm your position." |
| "Control, Colt 1, entry west." *(still 30 miles out)* | "Colt 1, Control, negative. I show you 30 miles north of Kutaisi. Confirm your position." (and **not** handed to Tower) |

### Automatic calls (no pilot action)

- **ATIS** broadcasts every 60 s on 270.500 (§10).
- **CTR warning** if you enter controlled airspace without a clearance:
  "Colt 1, Tower, you are entering controlled airspace without clearance.
  Squawk 4201 and state intentions." (§6)
- **Go-around** if the runway is occupied while you are on final:
  "Colt 1, Tower, go around, runway 25 is occupied." (§7)
- **Rejoin** if you fly away from your approach without a word:
  "Colt 1, Tower, rejoin left downwind for runway 25." (§7)

---

## 12a. Light path (short version)

The full walkthrough in §12 is the complete Master Arms sequence. If you want a
**light** version — one aircraft, the fewest calls that still exercise the whole
state machine — use the path below. It skips the Ground phase (no clearance or
taxi; go straight to Tower) and the overhead break (report "on final" directly).
Every reply here is the bot's actual output. Kneeboard card:
`kneeboard/04-light-path.jpg`.

### Takeoff (Tower → Control)

| # | Freq | Pilot says | Bot replies |
|---|------|-----------|-------------|
| 1 | Tower | "Tower, Colt 1, ready for departure." | "Colt 1, Tower, line up and wait runway 25." |
| 2 | Tower | "Line up and wait 25, Colt 1." | *(silent)* — then, once lined up, "Colt 1, Tower, cleared for takeoff runway 25." |
| 3 | Tower | *(no call needed)* | "Colt 1, Tower, contact Control on channel 8." *(Tower hands off unprompted once you are past the runway; "airborne" also works)* |
| 4 | Control | "Control, Colt 1, at 1500 ft." | "Colt 1, Control, radar contact, climb to the assigned Angels level (12–18)." |

### Return & landing (Control → Tower)

| # | Freq | Pilot says | Bot replies |
|---|------|-----------|-------------|
| 5 | Control | "Kutaisi Control, Colt 1, inbound 35 miles north at Angels 12." | "Colt 1, Control, radar contact, turn right heading 150 to join via Entry East." *(heading + turn computed)* |
| 6 | Control | "150 to join via Entry East, Colt 1." | "Colt 1, Control, descend to 1500 feet." |
| 7 | Control | "Descend to 1500 feet, Colt 1." | *(silent)* — then, in the assigned entry's lead-in zone while inbound, "Colt 1, Control, contact Tower on channel 7." |
| 8 | Tower | "Tower, Colt 1, Entry East." | "Colt 1, Tower, report runway in sight." |
| 9 | Tower | "Colt 1, runway in sight." | "Colt 1, Tower, cleared for left overhead break runway 25." |
| 10 | Tower | "Colt 1, on final." | "Colt 1, Tower, wind calm, runway 25, cleared to land." |
| 11 | Tower | *(touch down — no call needed)* | "Colt 1, Tower, contact Ground on channel 6." *(unprompted handoff once rolling out; a "runway vacated" call also works)* |

That is ~10 calls for a full circuit, versus ~21 in §12. The Control→Tower switch
at step 7 is pilot-initiated (as in the full walkthrough; the bot does not require
a formal handoff there). You could shorten it further (report "on final" straight
after runway in sight), but steps 7–9 are the natural light form. Lost at any
point? Say **"Trainer, <callsign>, help"** on any frequency for a state-aware hint (§3a).

> The bot does not *require* the Ground steps, the readbacks, or the overhead
> break — they are the realistic/complete track. The light path above is fully
> accepted by the state machine (verified against the real `AtcBrain`).

---

## 13. Live map view

The bot can serve a **live map** of the airfield it is managing, for an
overview of the traffic and each pilot's state. Start it with `--map-port`:

    uv run atc_bot.py --airfield Kutaisi --map-port 8080

Then open `http://<host>:8080/`. It can also run standalone (no bot, no SRS)
with `uv run map_server.py --airfield Kutaisi --port 8080`.

The page is **Leaflet** with a configurable **base map** (loaded from a CDN) and
shows:

- **Base map**: chosen by `airspace.json` `map.base` (`--base-map` overrides).
  - **`dcs`** (default) — the **DCS Caucasus terrain tiles**
    (`http://dcsmaps.com/caucasus/{z}/{x}/{y}.png`, a community tile server of
    the in-game map). These are in **DCS's own coordinates**, so the base map
    lines up with `airspace.json` and with the aircraft. Native detail is only
    to zoom 12; beyond that the tiles are upscaled (blurry but zoomable).
    On top of the tiles (and **under** CTR / chart / traffic) the map can
    fetch Flappie's WMS overlay — airbases, towns, roads, navaids — toggled
    with **Vectors**. Single-tile so labels are not sliced; config is
    `map.layers.dcs.wms` in `airspace.json`.
  - **`osm`** — OpenStreetMap. Only a *visualization*: it is the real-world
    base, which need not match DCS geometry (see §9/§13 and `GEOREF.md`).
  The tile layers live in `airspace.json` `map.layers`, so a new source is just
  config.
- **Airspace** from `airspace.json`: the CTR polygon (surface–ceiling), the
  entry/exit gates, runway thresholds, taxi routes and parking areas.
- **Aircraft**: every player aircraft, positioned live from the state bridge,
  labelled with **callsign · flight phase** and coloured by the **controller**
  they last talked to (Ground amber, Tower green, Control blue). A tooltip
  shows type, altitude and heading; a side table lists callsign, phase, altitude
  and heading.
- **Wind arrow**: a cyan arrow based at the chart **TWR** (`airspace.json`
  `tower_pos`, georeferenced from the overlay star). Falls back to a live DCS
  tower position, then mid-runway. Points **downwind**; the label is
  meteorological FROM (`030°`). Orange dashed circle: TopGun bust (200 m).
- **AI air traffic**: AI planes/helicopters within 150 NM of the field, as small
  grey (blue) / red (red) triangles, so you can see the traffic the bot
  sequences against. The page draws only those in the **current viewport**, so
  zooming and panning declutter naturally.
- **Flight paths**: each aircraft leaves a coloured **trail** (matching its
  controller colour) showing where it has been. The trail is recorded by
  `map_server.TrackHistory` on each poll: it keeps up to `TRACK_MAX_POINTS`
  (10800, about 3 hours of flying at one point per second; then the oldest go),
  however far away the aircraft is, and skips points closer than
  `TRACK_MIN_MOVE_NM` (0.02 NM) so a
  parked aircraft does not fill the trail with dots. Trails are **retained**
  when the aircraft leaves the mission or the pilot quits the slot (they are
  drawn dimmed and dashed, as history), so a completed sortie stays reviewable
  after log-off — they are only cleared by `reset`, a server restart, or a new
  session (see *Debrief / after-action review* below).
- **Comm markers**: small dots on the path where the pilot called (blue), where
  the ATC reply came (green), and where the **brain changed phase** (amber,
  labelled with the new phase). Hover a dot to see the time, agency and the call
  text (or the phase) — so you can see *where* you were when you said something,
  *where* the answer came, and *when* the state machine advanced. ATC replies are
  pinned to the pilot's last known position (the reply opens with the callsign,
  which identifies the flight). Each path point also carries the **altitude**.
  **Every** comm is captured — pilot calls, controller replies, and the
  **automatic** calls (CTR warning, go-around, altitude bust, runway incursion)
  all flow through the same chatter path, so the timeline is complete.

Data comes from the same sources the bot uses — positions from the state bridge
(`state_client`), phases from the shared `AtcBrain` (`PilotState.phase`), and
geometry from `airspace.json` — so the map always agrees with what the
controllers are saying. The JSON endpoint is `/api/atc`; the page polls it every
2 seconds.

### Chatter log

The map has a collapsible **Chatter** drawer at the bottom showing recent radio
traffic: every pilot transmission (as the bot understood it), every ATC reply, and the
ATIS broadcast — each with time, frequency, agency and text. It is useful for
live debugging ("did the bot hear me? what did it reply?").

Each agency has a **checkbox filter** (Ground / Tower / Control / ATIS), so you
can hide the ATIS spam and watch just the controller you care about. The log
keeps the last 200 events.

### REC: save what is said

The **REC** button on the map page (8090, nowhere else) saves the calls of the pilots and of ATC
as sound, for the replay in the viewer and for debugging. It is off by default, stays
on until somebody turns it off, and a restart of the bot keeps it. While it is on, the
button is red: "REC since 19:02 · 34 calls saved".

- Everybody in the game gets a text when it is turned on or off, and so does who joins
  while it is on. It asks who does not want it to leave, or not to call ATC. There is
  no choice per pilot, and no check that the text was read. Who is on SRS without an
  aircraft is recorded, but gets no text.
- Every pilot call on the ATC channels is saved, also one that the bot did not
  understand or use. ATC is saved as it was sent, so a later change of voice or speed
  does not matter; a call that was cancelled before it went on the air has no sound.
  ATIS is text only.
- One small Ogg file per call in `atc/debrief/voice/`, about 3.5 KB for each second,
  named after the time and the SRS name (`20261227-190233-417_maverick.ogg`,
  `..._atc-tower.ogg`). The packets are those of SRS, not encoded again (`voice_recorder.py`). Nothing is
  deleted by itself.
- To remove somebody's voice, delete their files; the text of the call stays:
  `docker exec dcs-atc-bot sh -c 'rm /data/atc/src/atc/debrief/voice/20261227-*_maverick.ogg'`

### Debug page for OpenKneeboard

`http://<host>:8090/debug` shows live what ATC thinks of each pilot, for a
developer in the cockpit. It is made for one portrait **Web Dashboard** tab in
OpenKneeboard, without mouse or zoom. Bind *Next page* and *Previous page* there:

- **EVERYONE** — one line per aircraft, with what ATC is waiting for. When they do not
  all fit (about 16), each flight gets one line ("Colt 1 4-ship"); a wingman then only
  has their own when ATC waits for them, a frequency is wrong or they are more than 5 NM
  from the lead. Is that still too much, then flights with nothing to do are left out
  first and counted: "and 3 more flights";
- **AUTO** — the flight that called last;
- **one page per live flight**, at most nine. A flight keeps its page until a minute
  after everybody has left;
- **GROUND, TOWER, CONTROL, AWACS** — one page per agency: its part of the map, who
  it talks to and what they were given, and all calls on its frequency. TOWER also
  tells who has the runway, who lands and who is next to depart, by the rules the
  bot itself uses. The map stays still, except that AWACS zooms out from the field
  and the bullseye as far as its flights need. AWACS also shows the hostile groups as
  "request picture" gives them (on the edge when they are outside the map), tankers, radar contact (a green ring, dashed orange
  when there is none yet) and training tasks (purple, green when done).

A formation is one page, as is an aircraft with a crew: everyone on SRS in the
same aircraft is named, also who never speaks. OpenKneeboard goes back to page 1
when the list of pages changes, so pages come and go **only while page 1 shows**;
other pages say "1 new flight, see page 1".

`/debug?loop` has no such limit: flights come and go on any page. OpenKneeboard then
only knows three pages, and the page sees from those which way you turned. It needs
**First and last pages loop** in OpenKneeboard's advanced settings (for all tabs), and
OpenKneeboard's own page numbers and bookmarks mean nothing for this tab.

A flight page shows phase, agency and whether that frequency is set on SRS (a red
"✗ on Ground" tells what they listen to instead), what
ATC is **waiting for** and since when, the sub-state from `trainer, info`, a map
that keeps the flight in the middle and picks its own zoom by airspeed (taxi,
circuit, or free flight), and the
latest radio calls, the last one on top: pilots on the left with a jet
and their number, ATC on the right with the icon and colour of the agency (tower,
tug, radar picture, AWACS). An ATC call is shown without the callsign and agency it
opens with. The "2", "3" of the wingmen are small jets on the line of the check-in
they answer. The map has the same check zones in the same colours as the
map view; the handoff zone of an arrival's own gate is brighter. The time since the last call is at the top. A red bar tells
when the bot or DCS stops answering, so a frozen page does not look like a silent
ATC.

Each aircraft also shows its **transponder** (mode 3, as SRS knows it): "IFF 0300 ✓"
when the code belongs to its callsign by the MA lineup kneeboard, "IFF 0204 Colt 2-1"
when it is the code of another, only the code when it is not in the list, and "none"
when it is not set or SRS cannot read it in that aircraft. The Hornet's is only known
after the IFF page on the UFC was opened. How it
decides the callsign is in §2. Every change is also in the session file ("squawk <name>") and in
the pilot's debrief (`transponder`). The list is in `transponder.py`.

`/debug?flight=2` (the second live flight) and `/debug?page=tower` (or `ground`,
`control`, `awacs`, `everyone`, `auto`) always show that page, for a tab of its own. An ordinary browser is sent to `/debug/test`, where the
same page has Previous and Next buttons (or the arrow keys) that work as in
OpenKneeboard. The page always shows live data, also
while the map replays a debrief. The data is `/api/debug` (`debug_page.py`).

Friends on the internet get the same page through the public viewer, by a personal link
that works while they are on SRS; see *Public viewer* in the [README](README.md).

The pages use OpenKneeboard's experimental `PageBasedContent` feature. Bookmarks
on them, except on the first page, are lost when OpenKneeboard restarts.

### Simulation

`simulator.py` shows its test flights on the same page, on port 8091, with an
orange SIMULATION bar for scenario, pause and speed (see `CONTRIBUTING.md`). A
live bot never shows it: the bar and `POST /api/simulation` exist only there.

### Debrief / after-action review

Because trails are retained (not pruned) when a pilot leaves, you can review a
whole flight — including one that ended with you logging off. To make that
survive a **bot restart**, enable the debrief file with `--debug`:

    uv run atc_bot.py --airfield Gudauta --map-port 8090 --debug

This autosaves every trail + comm marker to **`/tmp/atc_tracks.json`** (override
with `--tracks-file <path>`) every ~10 s and once on exit. On startup the map
**restores** that file, so the previous sortie is still drawn (dimmed) next time
you open the map — reopening `http://<host>:8090/` shows the finished flight for
review. `start_bot.sh` deletes `/tmp/atc_tracks.json` at the start of each run,
so each session begins clean; use `--tracks-file` (or run `map_server.py`
directly) if you want to keep accumulating history across restarts. The
standalone `map_server.py` accepts `--debug` and `--tracks-file` too.

> No extra Python dependencies: the server is stdlib `http.server`
> (`atc/map_server.py`), and the page is plain HTML/JS in `atc/web/`. If the
> state bridge is down the map still renders the airspace and shows a
> "DCS offline" note.

For debugging, the file also holds data that the map does not show: the exact
situation of every pilot call (`situations`) and of every call ATC made by itself
(`automatic`), how well each pilot call was heard (`speech` in the chatter), and
the bot version and terrain source (`bot`). `atc/cases.py scan` and
`atc/cases.py auto` replay them.

A pilot's file only tells that pilot's story. For a flight with several pilots
there is also one **session file** (`debrief/session_<airfield>_<time>.jsonl`,
one line per event, a new file after an hour without anyone). It holds:

- all radio in order, also from people on SRS who match no aircraft;
- transmissions that were not used and why, and how long each ATC call waited
  before it got on the air;
- joins and leaves, with the name of each pilot's debrief file;
- every change of the bot's general state: runway, wind, solo mode, who has
  which callsign, each pilot's phase, who is on SRS and on which frequencies,
  and whether the DCS bridge answers;
- errors in the radar monitor or in a radio worker.

Read it with `atc/cases.py session <file>`; `--short` shows only what deserves a
look. The map and the viewer do not use it.

### Sessions in the viewer

The public viewer shows saved flights by **session**: all flights that overlap in
time, from when the first pilot appears until the last one leaves. The viewer
finds them by itself from the debrief files; a break of up to 5 minutes (crashed
and back again) is still the same session. The dropdown lists them, newest first:
"2026-12-26 18:44-19:47 · Echo 2-1, Echo 2-2, Adder 1-1".

On the right are the flights of the session, all shown at first:

- untick a flight to hide its path, radio marks, tasks and radio calls;
- **only** shows that flight alone, **Show all** brings the others back;
- point at a flight, and its path stands out from the others.

The radio log holds the calls of all shown flights in the order of time. Who flew
twice in a session is listed twice, the second path as "Adder 1-1 (2)". The bot's
own map page still loads one debrief at a time. (`viewer.list_sessions`,
`session_snapshot`; `/api/sessions` and `/api/session/<id>`.)

A session opens with everything drawn. The **time bar** at the bottom plays it,
or goes to any moment (`web/playback.js`):

- drag the bar, or play at x1, x2, x3, x5 or x10. Space plays and pauses, the
  left and right arrows go 10 seconds back or forth;
- each aircraft shows its phase, altitude and ground speed. What it has flown is
  bright, the rest of its path is faint. Radio marks, bullseye calls and
  training tasks appear when they were made;
- what is said comes up as in a comic (`web/balloons.js`): a round balloon at the
  pilot who talks, a square box in the agency's colour for ATC, at the aircraft it
  talks to. It stays as long as it takes to read, also at x10. **Talk** hides them;
- the latest call has a filled number and the full outline. The number (#62) is
  the same in the balloon, on the bar and in the radio log, whatever is hidden;
- a radio line runs between the airport and the aircraft for the latest call with
  Ground, Tower or Control, in the direction of the talk. Not when they are close
  on the screen (taxi). For Stingray it runs from an AWACS. That one is made up,
  as Stingray has no aircraft in the mission: it is placed where nobody flew in the
  session;
- **Prev** and **Next** (arrow up and down) go from call to call and pause there.
  With **Animate**, Next flies everybody there, at x10 or faster (2 seconds at
  most); Next once more on the way is there at once, and so is a held key. Without
  it each step is a jump. Prev always jumps.
  The calls just before stay up, so one sees what is answered. Only the calls in
  the radio log count: untick flights or agencies to step through the others;
- the small marks on the bar are radio calls (blue: pilot, green: ATC). The radio
  log follows, and a click on a call goes to that moment;
- **Whole session** leaves playback.

- **Skip silence** plays at the chosen speed while somebody talks, and rushes
  through the rest;
- **◎** (follow) at a flight, or a click on an aircraft, keeps it in the middle of the
  map. Dragging the map ends it;
- calls that went wrong are marked on the bar, in the log and in the balloon: "say
  again" (yellow), corrected by ATC (red), go-around (pink). **Issues** (shift +
  arrow down) goes to the next one;
- a "DEBUG" said on the radio, with its note, is one too (orange): a balloon and a
  "D" where it was said, and a line in the log. All who can log in can read it;
- what the bot asked the language model is hidden; tick **debug** to see it in the
  log;
- **Copy link** gives a link to that moment, for others with a login.

A session that was recorded (see *REC* above) has a **Sound** button. The calls with
sound have a loudspeaker in the log and in the balloon. One hears it when playing
at x1, when going from call to call, and with a click on the call or the loudspeaker;
faster than x1 there is no sound. Such a call is shown from when it began on the
air, others from when the bot had understood or decided them. (`web/sound.js`, `/api/voice/<file>`,
only after login.)

All times are those of the reader's own clock. AI traffic is not saved, so not
shown. Sessions from before 29 November 2026 have no times on their paths, and so no
time bar.

### Chart overlay (georeferenced kneeboard)

**All ATC geometry lives in `airspace.json`, in DCS's coordinate system.** The
base map (OpenStreetMap) is only a *visualization* — the ATC logic never needs
it, and OSM/real-world positions need not match DCS. A plane in DCS lines up
with the `airspace.json` zones (CTR, holding, occupancy corridor), and the chart
overlay is aligned to **`airspace.json`** too, so image and zones agree.

The map can overlay the aerodrome chart, toggled with the **Chart** checkbox.
The chart is **warped to a north-up grid** first (Leaflet's `imageOverlay` is
axis-aligned; charts are rotated relative to north).

Generate an overlay from two clicks with `scripts/georef_tool.py` (**recommended
— see `GEOREF.md`**):

    uv run --with pillow --with numpy python scripts/georef_tool.py <Airfield> \
        --chart <chart.jpg> --crop x0 y0 x1 y1

It aligns the image to the airfield's **configured runway** (`airspace.json`)
with a similarity (uniform scale + rotation, no shear) from the two clicked
runway ends, and writes `atc/web/overlays/<airfield>.png` + `.json`. The older
`atc/georef.py` (control points + affine) still exists (used for Kutaisi).

The overlay is optional: if no `<airfield>.png`/`.json` exists, the map just
skips it. The same georeferencing was used to place the parking areas (see §9).

The full step-by-step runbook (finding control points, detecting the red
markers, fitting/validating the transform, warping, and the control points on
file for Kutaisi and Gudauta) is in **`GEOREF.md`**.
