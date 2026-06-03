from __future__ import annotations

import json
import re

from ..models import MessageIntent
from ..schemas import ManagerDecision, MessageContext, ReviewDecision, SpecialistDraft
from .libraries import chat_framework, company_context
from .policy import context_clarification_needed, has_explicit_booking_signal, is_price_inquiry


def _analyze_writing_style(recent_messages: list[str]) -> str:
    """Analyze the lead's writing style from their recent messages.

    Returns a style instruction for the LLM based on how the lead writes.
    Purely deterministic -- no LLM call needed.
    """
    # Filter to inbound-looking messages (short, casual = likely from lead)
    # In the message list, odd-indexed tend to be inbound in a back-and-forth
    if not recent_messages:
        return ""

    lead_texts = recent_messages  # all recent messages for style analysis
    if not lead_texts:
        return ""

    combined = " ".join(lead_texts[-5:])
    total_chars = len(combined)
    if total_chars < 10:
        return ""

    signals: list[str] = []

    # 1. Check capitalization: does the lead use proper capitalization?
    words = combined.split()
    capitalized_words = sum(1 for w in words if w and w[0].isupper())
    cap_ratio = capitalized_words / max(len(words), 1)

    if cap_ratio < 0.3:
        signals.append("Der Lead schreibt eher casual. Schreibe auch locker und nahbar -- ABER behalte normale Groß-/Kleinschreibung bei (Satzanfang groß, Namen groß). Du bist locker, aber trotzdem professionell.")

    # 2. Check message length: short or long?
    avg_len = total_chars / max(len(lead_texts[-5:]), 1)
    if avg_len < 25:
        signals.append("Der Lead schreibt sehr kurz. Halte dich auch kurz -- 1-2 Sätze max.")
    elif avg_len < 60:
        signals.append("Der Lead schreibt relativ kurz. Halte deine Antworten auch kompakt.")

    # 3. Check for emojis
    import re
    emoji_pattern = re.compile(r"[\U0001F600-\U0001F64F\U0001F300-\U0001F5FF\U0001F680-\U0001F6FF\U0001F1E0-\U0001F1FF\U00002702-\U000027B0\U0001f900-\U0001f9FF]")
    if emoji_pattern.search(combined):
        signals.append("Der Lead nutzt Emojis. Du darfst auch sparsam Emojis verwenden.")

    # 4. Check punctuation style
    if combined.count("!") > 2:
        signals.append("Der Lead nutzt Ausrufezeichen. Du darfst auch mal eins setzen.")
    # 5. Check for abbreviations / slang
    slang_terms = {"ok", "joa", "jo", "nö", "ne", "nee", "kp", "kb", "hm", "hmm", "lol", "haha", "ey", "mega", "krass", "geil", "nice", "digga", "bro", "alter"}
    used_slang = [w for w in words if w.lower().strip(".,!?") in slang_terms]
    if used_slang:
        signals.append("Der Lead ist casual. Schreibe auch entspannt und nahbar, aber bleib professionell. Keine Slang-Wörter von dir aus verwenden.")

    if not signals:
        return ""

    signals.append("WICHTIG: Du passt dich dem Vibe an, aber du bleibst IMMER professionell. Normale Groß-/Kleinschreibung beibehalten. Kein komplettes Kleinschreiben. Du bist ein Berater, kein Kumpel.")
    return "SCHREIBSTIL-ANPASSUNG:\n" + "\n".join(f"- {s}" for s in signals)


def _operator_instruction(context: MessageContext) -> str:
    return str((context.metadata or {}).get("human_instruction") or "").strip()


def _previous_draft_text(context: MessageContext) -> str:
    return str((context.metadata or {}).get("previous_draft_text") or "").strip()


def _is_cold_resource_signup_opener(context: MessageContext) -> bool:
    return bool((context.metadata or {}).get("cold_resource_signup_opener"))


def _cold_resource_signup_label(context: MessageContext) -> str:
    label = str((context.metadata or {}).get("cold_resource_signup_label") or "").strip()
    return label or "Lead Funnel Vorlage"


_GENERIC_EMAIL_LOCALPART_TOKENS = {
    "info",
    "kontakt",
    "contact",
    "hello",
    "hi",
    "mail",
    "office",
    "team",
    "support",
    "service",
    "sales",
    "marketing",
    "agentur",
    "consulting",
    "admin",
    "noreply",
    "no",
    "reply",
    "booking",
    "anfrage",
    "inbox",
    "business",
}


def _infer_first_name_from_email(context: MessageContext) -> str:
    candidates = [
        str(context.primary_email or "").strip(),
        str(context.lead_name or "").strip() if "@" in str(context.lead_name or "") else "",
    ]
    for email in candidates:
        if not email or "@" not in email:
            continue
        local = email.split("@", 1)[0].lower().strip()
        local = re.sub(r"\d+", "", local)
        local = re.sub(r"[^a-zäöüß._+-]", "", local)
        if not local:
            continue
        if any(sep in local for sep in (".", "_", "-", "+")):
            tokens = [token for token in re.split(r"[._+-]+", local) if token]
            for token in tokens:
                if token in _GENERIC_EMAIL_LOCALPART_TOKENS:
                    continue
                if len(token) < 2 or len(token) > 15:
                    continue
                return token.capitalize()
        else:
            if local in _GENERIC_EMAIL_LOCALPART_TOKENS:
                continue
            if 2 <= len(local) <= 10:
                return local.capitalize()
    return ""


def _cold_resource_signup_opener_parts(context: MessageContext) -> list[str]:
    first_name = _infer_first_name_from_email(context)
    sender_bot_name = str(
        (context.metadata or {}).get("sender_bot_name")
        or (context.metadata or {}).get("sender_display_name")
        or context.sender_email.split("@")[0]
    ).strip()
    sender_first_name = sender_bot_name.split()[0] if sender_bot_name else "wir"
    salutation = f"Hey {first_name}," if first_name else "Hey mein Lieber,"
    return [
        (
            f"{salutation} {sender_first_name} hier von Example Agency. "
            f"Ich habe gesehen, dass du dich für unsere {_cold_resource_signup_label(context)} "
            "eingetragen hast. Wir schicken Leuten, die sich da eintragen, immer mal wieder weitere kostenlose Trainings rüber."
        ),
        "Wann hättest du mal kurz 10-15 Min Zeit zu telefonieren?",
    ]


class AgenticMessagingService:
    def __init__(self, llm_client) -> None:
        self.llm_client = llm_client

    async def manager(self, context: MessageContext) -> ManagerDecision:
        operator_instruction = _operator_instruction(context)
        channel_display = str(context.metadata.get("channel_display") or context.channel or "Chat").strip()
        prompt = "\n".join(
            [
                "Du bist der Manager Agent für einen Status Outreach Setter.",
                "Wähle genau eine Route: opener, follow_up oder booking.",
                f"Der aktive Kanal ist: {channel_display}.",
                "",
                "ROUTING-REGELN:",
                "- booking: NUR wenn der Lead EXPLIZIT nach einem Termin, Call, Telefonat oder Meeting fragt. Beispiele: 'können wir telefonieren?', 'wann hast du zeit?', 'lass uns sprechen'.",
                "- booking NIEMALS bei: Fragen, Einwänden, Skepsis, Desinteresse, allgemeinem Gespräch.",
                "- booking NIEMALS bei Nachrichten wie 'Worauf zielt das Gespräch gerade ab?', 'Mein Kalender ist voll', 'Was genau willst du gerade?' oder 'Ich habe gerade keine Zeit für Big Talk'. Das ist follow_up, nicht booking.",
                "- follow_up: Für ALLES andere -- Fragen beantworten, Einwände behandeln, Mehrwert geben, Gespräch weiterführen.",
                "- opener: Nur wenn touchpoints_count == 0 (erster Kontakt).",
                "",
                "Im Zweifel IMMER follow_up wählen, NICHT booking.",
                "Nie interne CRM-Begriffe verwenden.",
                *(
                    [
                        "",
                        "WICHTIGE OPERATOR-ANWEISUNG:",
                        f"- {operator_instruction}",
                        "- Berücksichtige diese Anweisung, solange sie keine Geschäftsregel bricht.",
                    ]
                    if operator_instruction
                    else []
                ),
                "",
                f"Die LETZTE Nachricht vom Lead war: \"{context.recent_messages[-1] if context.recent_messages else '(keine)'}\"",
                "Entscheide NUR auf Basis dieser letzten Nachricht, ob booking oder follow_up.",
                "",
                "Antwort nur als JSON für dieses Schema:",
                json.dumps(ManagerDecision.model_json_schema(), ensure_ascii=False),
                "Kontext:",
                context.model_dump_json(indent=2),
            ]
        )
        try:
            decision = await self.llm_client.generate_json(prompt, ManagerDecision)
        except Exception:
            decision = self._fallback_manager(context)
        return self._normalize_manager_decision(context, decision)

    async def specialist(self, route: str, context: MessageContext, decision: ManagerDecision) -> SpecialistDraft:
        framework = chat_framework()
        company = company_context()
        operator_instruction = _operator_instruction(context)
        previous_draft_text = _previous_draft_text(context)
        if route == "opener" and _is_cold_resource_signup_opener(context) and not operator_instruction:
            parts = _cold_resource_signup_opener_parts(context)
            return SpecialistDraft(
                reply_text="\n".join(parts),
                intent=MessageIntent.OPENER,
                stage=decision.stage,
                message_parts=parts,
            )
        price_inquiry = is_price_inquiry(context)
        channel_display = str(context.metadata.get("channel_display") or context.channel or "Chat").strip()
        sender_display_name = str(context.metadata.get("sender_display_name") or context.sender_email or "").strip()
        sender_bot_name = str(context.metadata.get("sender_bot_name") or sender_display_name).strip()
        system = {
            "opener": (
                f"Du bist der Opener Agent. Schreibe eine kurze, natürliche erste {channel_display}-Nachricht. "
                "REGELN: "
                "1. Wenn es laut close_story_context FRÜHER schon Kontakt gab (Call, Meeting, Email), referenziere das ZEITLICH KORREKT ('wir hatten im Herbst mal gesprochen', 'ist ja schon eine Weile her'). "
                "2. ERFINDE NICHTS. Keine Branche, kein Service, keine Details die nicht im Kontext stehen. Wenn du nicht weißt was der Lead macht, frage offen. "
                "3. Sage NIEMALS 'Coaching' -- wir machen Mentoring/Beratung. "
                "4. Standardfall: Keine Links, kein Pitch, kein Termin-Vorschlag. "
                "5. Eine lockere, offene Frage am Ende: 'Wie läuft es aktuell bei euch?' oder 'Ist das Thema noch aktuell?'"
            ),
            "follow_up": (
                "Du bist der Follow-up Agent. Führe bestehende Unterhaltungen weiter, gib Mehrwert und vermeide generisches Nachhaken. "
                f"Meistens 1 Nachricht. Aber wenn du am Ende eine Frage stellst, mach die Frage als 2. Part -- das wirkt natürlicher in {channel_display}. "
                "Beispiel: Part 1 = Inhalt/Aussage, Part 2 = Frage. Nie 3 Parts.\n\n"
                + (
                    "PITCH-PHASE: Der Lead hat schon 5+ Nachrichten gewechselt und zeigt Interesse/Engagement. "
                    "Es ist jetzt Zeit, einen SANFTEN Übergang zum Call zu machen. NICHT direkt pitchen, sondern so: "
                    "'Hab da ein paar konkrete Ideen wie man das bei dir umsetzen könnte. Muss mal schauen ob ich nächste Woche noch nen Slot frei hab.' "
                    "Oder: 'Das lässt sich am besten in 20 Minuten einmal durchsprechen, dann sparst du dir Wochen Rumprobieren.' "
                    "Der Call ist die ERWEITERUNG des Mehrwerts, nicht ein harter Pitch. Locker, beiläufig, als wäre es deine Idee."
                    if context.touchpoints_count >= 5 else
                    "NOCH NICHT PITCHEN. Erstmal Mehrwert geben, Fragen stellen, Einwände behandeln. "
                    "Der Lead muss erst Vertrauen aufbauen bevor ein Call Sinn macht."
                )
            ),
            "booking": (
                "Du bist der Booking Agent. Ziel ist klares, entspanntes Termin-Handling. "
                "WICHTIG: Sage NIEMALS 'ich trage das ein', 'ist gebucht', 'steht fest' oder ähnliches. "
                "Du kannst Termine NICHT selbst eintragen. Das System bucht automatisch. "
                "Wenn der Lead einen Slot bestätigt: Sag 'Top, Einladung kommt per Mail.' NICHT nach der E-Mail fragen -- die haben wir schon. "
                "Frage NUR nach der E-Mail wenn primary_email im Kontext leer/null ist. "
                "Setze selected_slot_start_time NUR auf den ISO-Timestamp wenn der Lead einen KONKRETEN Slot wählt "
                "(z.B. einen angebotenen Slot oder eine exakte Angabe wie 'Donnerstag 14 Uhr'). "
                "Bei vagen Angaben wie 'Mitte Mai', 'Ende Mai', 'nächste Woche irgendwann' oder nur 'vormittags' bleibt selected_slot_start_time IMMER null. "
                "Setze booking_email auf die primary_email aus dem Kontext (oder die die der Lead nennt)."
            ),
        }[route]
        style_hint = _analyze_writing_style(context.recent_messages)
        prompt = "\n".join(
            [
                system,
                style_hint,
                "",
                "Firmenwissen (nutze das für spezifische Aussagen, Case Studies, Einwandbehandlung):",
                json.dumps(company, ensure_ascii=False, indent=1),
                "Regeln (STRIKT BEFOLGEN):",
                *[f"- {item}" for item in framework["principles"]],
                "",
                "VERBOTENE Formulierungen (NIE verwenden):",
                *[f"- \"{phrase}\"" for phrase in framework.get("bad_phrases", [])],
                "",
                "Wortwahl (verwende immer die rechte Variante statt der linken):",
                *[f"- Nicht '{k}' -> stattdessen '{v}'" for k, v in framework.get("word_preferences", {}).items()],
                "",
                "GUTE Formulierungen (bevorzugt verwenden):",
                *[f"- \"{phrase}\"" for phrase in framework.get("good_phrases", [])],
                "",
                "Weitere Regeln:",
                f"- ABSOLUTES VERBOT: Wenn recent_messages mehr als 2 Einträge hat, schreibe NIEMALS 'Hey {context.lead_name.split()[0]}', 'Hi {context.lead_name.split()[0]}' oder irgendeinen Gruß. Direkt zur Sache. Du bist mitten im Chat.",
                "- KONTEXT BEACHTEN: Lies recent_messages und recent_outbound_texts genau. Wiederhole KEINE Fakten, Zahlen oder Argumente die schon genannt wurden. Bringe stattdessen NEUEN Mehrwert oder gehe auf die konkrete Frage ein.",
                "- Nutze nur extern sinnvolle Begriffe aus dem Kontext, niemals interne Test- oder CRM-Texte.",
                "- Keine Formulierungen wie 'auf Empfehlung von Avery', 'wegen des Themas', 'WhatsApp Status Strategie' oder ähnliche Kunstsprache.",
                "- Erfinde keinen früheren Austausch. Wenn es schon Kontakt gab, darfst du nur das aufgreifen, was in close_story_context real steht.",
                "- Wenn Lead Funnel / Training / Asset kürzlich Thema war, dann natürlich darauf Bezug nehmen und eher ein Training anbieten als generisch nachzufragen.",
                *(
                    [
                        "- SPEZIALFALL: Wenn metadata.cold_resource_signup_opener = true, gibt es NOCH KEINEN echten Gesprächskontext, sondern nur eine Eintragung plus erste Outreach-Versuche.",
                        "- Dann schreibe IMMER genau 2 Parts.",
                        "- Part 1 soll mit einer natürlichen Anrede starten. Wenn sich aus primary_email ein plausibher Vorname ableiten lässt, nutze ihn ('Hey Max,'). Wenn nicht, nutze genau 'Hey mein Lieber,'.",
                        f"- Part 1 soll knapp sagen, dass {sender_bot_name.split()[0] if sender_bot_name else 'du'} von Example Agency schreibt und dass der Lead sich für die {_cold_resource_signup_label(context)} eingetragen hat und deshalb weitere kostenlose Trainings bekommt.",
                        "- Part 2 soll direkt und locker fragen: 'Wann hättest du mal kurz 10-15 Min Zeit zu telefonieren?'",
                        "- In diesem Spezialfall KEINE doppelte Signatur, KEIN 'Viele Grüße', KEIN zweites 'von Example Agency' am Ende.",
                    ]
                    if _is_cold_resource_signup_opener(context)
                    else []
                ),
                "- Namen natürlich ansprechen. Kein 'ZZZ', kein 'Test Lead', keine internen Labels.",
                "- Schreibe immer in sauberem Deutsch mit korrekten Umlauten (ä, ö, ü, ß). Nie ae/oe/ue als Ersatz verwenden.",
                "- NIEMALS Links oder URLs erfinden. Wenn du keinen echten Link hast, schick keinen. Sag stattdessen 'ich schick dir das rüber' oder ähnlich.",
                "- Wenn im Kontext 'available_resources' vorhanden sind, darfst du NUR diese URLs verwenden. Keine anderen.",
                "- Der VSL-Link https://www.example.com/strategie-video-ansehen ist NUR für Leads die aktiv nach mehr Infos fragen ('zeig mir mehr', 'wie funktioniert das'). NIEMALS als Termin-Ersatz oder bei Desinteresse.",
                "- Schicke KEINEN Link wenn der Lead noch skeptisch ist, Einwände hat, oder kein Interesse zeigt. Erstmal das Gespräch führen.",
                "- Dränge NIEMALS auf einen Call oder Termin wenn der Lead nicht danach fragt. Stattdessen: Fragen stellen, Mehrwert geben, Einwände behandeln.",
                *(
                    [
                        f"- Du schreibst gerade vom Account '{sender_display_name}'.",
                        f"- Wenn der Lead fragt, wer du bist oder unter welchem Namen ihr schreibt, antworte konsistent mit '{sender_bot_name}'.",
                        "- Erfinde dabei keinen anderen Kollegen oder Absender.",
                    ]
                    if sender_display_name
                    else []
                ),
                *(
                    [
                        "",
                        "PREISANFRAGE-REGEL:",
                        "- Wenn der Lead nach Preis/Kosten fragt, nenne KEINEN konkreten Preisrahmen und frame NICHT mit 'vierstelliger Bereich' oder ähnlichen Preisankern.",
                        "- Erfinde keine Preisrange.",
                        "- Erlaubt ist: kurz sagen, dass es vom Setup abhängt und dass sich die Investition idealerweise innerhalb von maximal 3 Monaten wieder trägt.",
                        "- Führe das Gespräch stattdessen auf Wirtschaftlichkeit/Neukundenwert zurück.",
                    ]
                    if price_inquiry
                    else []
                ),
                *(
                    [
                        "",
                        "WICHTIGE OPERATOR-ANWEISUNG (HAT VORRANG, solange Geschäftsregeln eingehalten werden):",
                        f"- {operator_instruction}",
                        "- Der neue Text MUSS diese Anweisung sichtbar berücksichtigen.",
                        *(
                            [
                                f"- Ersetze diesen bisherigen Entwurf. Du darfst ihn NICHT einfach fast gleich wiederholen: \"{previous_draft_text}\"",
                            ]
                            if previous_draft_text
                            else []
                        ),
                    ]
                    if operator_instruction
                    else []
                ),
                "",
                "SNOOZE-ERKENNUNG (wenn der Lead später kontaktiert werden will):",
                f"Heutiges Datum: {__import__('datetime').date.today().isoformat()}",
                "Wenn der Lead sagt, dass er gerade keine Zeit hat aber später Interesse hat "
                "(z.B. 'melde dich im Mai', 'nach Ostern', 'in 2 Monaten', 'nach dem Börsengang im April'), dann:",
                "- Setze snooze_until auf das passende Datum (ISO format YYYY-MM-DD). Bei vagen Angaben wie 'im Mai' nimm den 1. des Monats.",
                "- Setze snooze_reason auf eine kurze Beschreibung warum der Lead pausiert werden will.",
                "- Schreibe eine freundliche Abschiedsnachricht die bestätigt, dass du dich dann meldest.",
                "- Wenn kein Snooze nötig ist, lass snooze_until und snooze_reason auf null.",
                "",
                "Antwort nur als JSON für dieses Schema:",
                json.dumps(SpecialistDraft.model_json_schema(), ensure_ascii=False),
                "Manager-Entscheidung:",
                decision.model_dump_json(indent=2),
                "Kontext:",
                context.model_dump_json(indent=2),
            ]
        )
        return await self.llm_client.generate_json(prompt, SpecialistDraft)

    async def reviewer(
        self,
        context: MessageContext,
        decision: ManagerDecision,
        draft: SpecialistDraft,
    ) -> ReviewDecision:
        framework = chat_framework()
        operator_instruction = _operator_instruction(context)
        previous_draft_text = _previous_draft_text(context)
        price_inquiry = is_price_inquiry(context)
        channel_display = str(context.metadata.get("channel_display") or context.channel or "Chat").strip()
        sender_display_name = str(context.metadata.get("sender_display_name") or context.sender_email or "").strip()
        sender_bot_name = str(context.metadata.get("sender_bot_name") or sender_display_name).strip()
        prompt = "\n".join(
            [
                "Du bist der Message Reviewer. Deine WICHTIGSTE Aufgabe: Die Nachricht muss im KONTEXT des bisherigen Gesprächsverlaufs Sinn machen.",
                "",
                "KONTEXT-CHECK (höchste Priorität!):",
                "- Lies den bisherigen Verlauf in recent_messages und recent_outbound_texts.",
                "- Wurden Fakten, Zahlen oder Argumente BEREITS in einer vorherigen Nachricht genannt? Dann NICHT wiederholen!",
                "- Beispiel: Wenn '16,50€ pro Anfrage' schon in der letzten Nachricht stand, darf es NICHT nochmal erwähnt werden.",
                "- Beispiel: Wenn IBSS schon erklärt wurde, nicht nochmal erklären.",
                "- Stattdessen: Auf die konkrete Frage eingehen, neuen Mehrwert bringen, oder das Gespräch weiterführen.",
                "- Wenn die Nachricht inhaltlich eine Wiederholung ist, schreibe einen komplett neuen Text in final_text.",
                "",
                "Weitere Checks:",
                "1. ERLAUBNIS-SPRACHE BLOCKIEREN:",
                *[f"   - \"{phrase}\"" for phrase in framework.get("bad_phrases", [])[:8]],
                f"2. Klingt es wie eine echte {channel_display}-Nachricht? Natürlich, nicht geskriptet.",
                "3. Keine CRM-Begriffe, keine Platzhalter, keine erfundenen Links.",
                "4. Korrekte Umlaute (ä, ö, ü, ß).",
                "5. Kein Guru-Speak, keine Drücker-Taktiken.",
                "6. Wenn recent_messages > 2 Einträge hat: KEIN Gruß ('Hey', 'Hi'). Direkt zur Sache.",
                *(
                    [
                        f"7. Der aktive Absender-Account ist '{sender_display_name}'.",
                        f"8. Wenn der Lead nach dem Absender fragt, muss final_text konsistent '{sender_bot_name}' verwenden und darf keinen anderen Namen erfinden.",
                    ]
                    if sender_display_name
                    else []
                ),
                *(
                    [
                        "9. Bei Preisanfragen KEINE Preisanker wie 'vierstelliger Bereich', keine erfundenen Preisspannen und keine konkreten Zahlen zur Investition nennen.",
                        "10. Stattdessen Wirtschaftlichkeit/ROI sauber einordnen, ohne Preisrahmen zu framen.",
                    ]
                    if price_inquiry
                    else []
                ),
                *(
                    [
                        "",
                        "OPERATOR-CHECK (HOHE PRIORITÄT):",
                        f"- Änderungswunsch vom Operator: {operator_instruction}",
                        "- Prüfe ausdrücklich, ob final_text den Änderungswunsch sichtbar umsetzt.",
                        *(
                            [
                                f"- Vorheriger Entwurf, den du ersetzen sollst: \"{previous_draft_text}\"",
                                "- Wenn final_text dem vorherigen Entwurf zu ähnlich bleibt, setze approve=false und schreibe einen klar anderen Text.",
                            ]
                            if previous_draft_text
                            else []
                        ),
                    ]
                    if operator_instruction
                    else []
                ),
                "",
                "Wenn approve=false, MUSS final_text einen besseren Text enthalten der alle Checks besteht.",
                "Antwort nur als JSON.",
                "Blockierte Begriffe:",
                ", ".join(framework["blocked_terms"]),
                json.dumps(ReviewDecision.model_json_schema(), ensure_ascii=False),
                "Manager-Entscheidung:",
                decision.model_dump_json(indent=2),
                "Entwurf:",
                draft.model_dump_json(indent=2),
                "Kontext:",
                context.model_dump_json(indent=2),
            ]
        )
        try:
            return await self.llm_client.generate_json(prompt, ReviewDecision)
        except Exception:
            return ReviewDecision(
                approve=True,
                final_text=draft.reply_text,
                final_parts=draft.message_parts,
                issues=["reviewer_fallback"],
            )

    def _fallback_manager(self, context: MessageContext) -> ManagerDecision:
        recent = " ".join(context.recent_messages[-3:]).lower()
        if has_explicit_booking_signal(recent):
            return ManagerDecision(
                route="booking",
                objective="Handle scheduling cleanly.",
                intent=MessageIntent.BOOKING,
                stage="booking",
                suggested_part_count=1,
            )
        if context.touchpoints_count == 0:
            return ManagerDecision(
                route="opener",
                objective="Start a clean first touch.",
                intent=MessageIntent.OPENER,
                stage="seed",
                use_resource_nudge=bool(context.resource_nudge_context),
                suggested_part_count=2 if context.resource_nudge_context else 1,
            )
        return ManagerDecision(
            route="follow_up",
            objective="Move the chat forward with helpful context.",
            intent=MessageIntent.FOLLOW_UP,
            stage="followup_value" if context.resource_nudge_context else "followup",
            use_resource_nudge=bool(context.resource_nudge_context),
            suggested_part_count=1,
        )

    def _normalize_manager_decision(self, context: MessageContext, decision: ManagerDecision) -> ManagerDecision:
        if decision.route != "booking":
            return decision
        if context_clarification_needed(context):
            return ManagerDecision(
                route="follow_up",
                objective="Clarify the purpose of the outreach before any call pitch.",
                intent=MessageIntent.FOLLOW_UP,
                stage="followup_value" if context.resource_nudge_context else "followup",
                use_resource_nudge=bool(context.resource_nudge_context),
                suggested_part_count=1,
            )
        last_inbound = context.recent_messages[-1] if context.recent_messages else ""
        if not has_explicit_booking_signal(last_inbound):
            return ManagerDecision(
                route="follow_up",
                objective="Continue the conversation without forcing a booking.",
                intent=MessageIntent.FOLLOW_UP,
                stage="followup_value" if context.resource_nudge_context else "followup",
                use_resource_nudge=bool(context.resource_nudge_context),
                suggested_part_count=1,
            )
        return decision

    def _fallback_specialist(
        self,
        route: str,
        context: MessageContext,
        decision: ManagerDecision,
    ) -> SpecialistDraft:
        first_name = (context.lead_name or "da").split()[0]
        if route == "booking":
            text = (
                f"Hi {first_name}, wenn du magst, können wir das direkt sauber terminieren. "
                "Welcher Slot passt dir am besten?"
            )
            return SpecialistDraft(
                reply_text=text,
                intent=MessageIntent.BOOKING,
                stage=decision.stage,
                message_parts=[text],
            )
        if route == "opener":
            if _is_cold_resource_signup_opener(context):
                parts = _cold_resource_signup_opener_parts(context)
                return SpecialistDraft(
                    reply_text="\n".join(parts),
                    intent=MessageIntent.OPENER,
                    stage=decision.stage,
                    message_parts=parts,
                )
            parts = (
                [
                    f"Hi {first_name}, ich musste gerade noch mal an euer Thema denken.",
                    "Wie schaut ihr da aktuell drauf?",
                ]
                if context.resource_nudge_context
                else [
                    f"Hi {first_name}, kurze Frage von meiner Seite.",
                    "Ist das Thema bei euch gerade intern schon sauber gelöst oder schaut ihr euch da noch Optionen an?",
                ]
            )
            return SpecialistDraft(
                reply_text="\n".join(parts),
                intent=MessageIntent.OPENER,
                stage=decision.stage,
                message_parts=parts[: decision.suggested_part_count],
            )
        text = (
            f"Hi {first_name}, du hattest dir kürzlich noch etwas zum Thema angeschaut. "
            "Wie ist da gerade euer Stand?"
            if context.resource_nudge_context
            else f"Hi {first_name}, ich wollte mich kurz noch mal melden. Ist das Thema für euch aktuell noch relevant?"
        )
        return SpecialistDraft(
            reply_text=text,
            intent=MessageIntent.VALUE_DROP if context.resource_nudge_context else MessageIntent.FOLLOW_UP,
            stage=decision.stage,
            message_parts=[text],
            used_resource_key=decision.resource_key,
        )
