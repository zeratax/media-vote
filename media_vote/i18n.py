"""UI strings, English and German. `t(lang, key, **fmt)`."""

from __future__ import annotations

STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "app": "media-vote",
        "sign_in": "Sign in",
        "sign_in_with_qc": "Sign in with Quick Connect",
        "qc_help": "Open Jellyfin on a device where you are signed in, go to Settings → Quick Connect and enter this code:",
        "qc_waiting": "Waiting for approval…",
        "qc_done": "I entered the code",
        "qc_expired": "The code expired. Start again.",
        "or_password": "or with your Jellyfin password",
        "username": "User name",
        "password": "Password",
        "login_failed": "Sign-in failed.",
        "too_many": "Too many attempts. Try again later.",
        "too_many_user": "Too many attempts for this user name. Sign-in with Quick Connect still works.",
        "queued": "Saved, applies within 2 minutes.",
        "too_late": "Too late: this title is being deleted right now.",
        "sign_out": "Sign out",
        "requests_title": "Still want it?",
        "later_note": "“Later” asks again in a month.",
        "requested_on": "You asked for {title} on {date} and haven't watched it yet.",
        "claimed_on": "You wanted to keep {title} (since {date}) and haven't watched it yet.",
        "seasons": "Seasons: {seasons}",
        "keep_it": "Yes, keep it",
        "can_go": "No, it can go",
        "leaving_title": "Leaving soon",
        "days_left": "{n} days left",
        "deleting_now": "being removed",
        "liked_it": "👍 I liked it",
        "want_to_watch": "🕒 Still want to watch",
        "claimed": "You want to keep it",
        "rate_title": "Rate what you watched",
        "tab_unrated": "To rate",
        "tab_rated": "Rated",
        "like": "👍",
        "dislike": "👎",
        "skip": "Skip",
        "later": "Later",
        "rate_caption": "You watched this. How was it?",
        "deck_hint": "Swipe: → 👍 keep · ← 👎 can go · ↑ skip",
        "deck_left": "{n} left",
        "deck_done": "All done for now. Thanks!",
        "clear": "Clear",
        "unskip": "Show again",
        "nothing": "Nothing here.",
        "more": "More",
        "back": "Back",
        "review": "Review",
        "home": "Home",
        "done": "Saved",
        "error": "That did not work.",
        "votes": "{likes} 👍 · {dislikes} 👎",
        "lang_other": "Deutsch",
    },
    "de": {
        "app": "media-vote",
        "sign_in": "Anmelden",
        "sign_in_with_qc": "Mit Quick Connect anmelden",
        "qc_help": "Öffne Jellyfin auf einem Gerät, auf dem du angemeldet bist, gehe zu Einstellungen → Quick Connect und gib diesen Code ein:",
        "qc_waiting": "Warte auf Bestätigung…",
        "qc_done": "Ich habe den Code eingegeben",
        "qc_expired": "Der Code ist abgelaufen. Bitte neu starten.",
        "or_password": "oder mit deinem Jellyfin-Passwort",
        "username": "Benutzername",
        "password": "Passwort",
        "login_failed": "Anmeldung fehlgeschlagen.",
        "too_many": "Zu viele Versuche. Bitte später erneut versuchen.",
        "too_many_user": "Zu viele Versuche für diesen Benutzernamen. Die Anmeldung mit Quick Connect geht weiterhin.",
        "queued": "Gespeichert, wird innerhalb von 2 Minuten übernommen.",
        "too_late": "Zu spät: dieser Titel wird gerade gelöscht.",
        "sign_out": "Abmelden",
        "requests_title": "Willst du das noch?",
        "later_note": "„Später“ fragt in einem Monat nochmal.",
        "requested_on": "Du hast {title} am {date} gewünscht und noch nicht geschaut.",
        "claimed_on": "Du wolltest {title} behalten (seit {date}) und hast es noch nicht geschaut.",
        "seasons": "Staffeln: {seasons}",
        "keep_it": "Ja, behalten",
        "can_go": "Nein, kann weg",
        "leaving_title": "Bald weg",
        "days_left": "noch {n} Tage",
        "deleting_now": "wird entfernt",
        "liked_it": "👍 Fand ich gut",
        "want_to_watch": "🕒 Will ich noch schauen",
        "claimed": "Du willst es behalten",
        "rate_title": "Bewerte, was du geschaut hast",
        "tab_unrated": "Zu bewerten",
        "tab_rated": "Bewertet",
        "like": "👍",
        "dislike": "👎",
        "skip": "Überspringen",
        "later": "Später",
        "rate_caption": "Geschaut. Wie war's?",
        "deck_hint": "Wischen: → 👍 behalten · ← 👎 kann weg · ↑ überspringen",
        "deck_left": "noch {n}",
        "deck_done": "Fertig für jetzt. Danke!",
        "clear": "Löschen",
        "unskip": "Wieder zeigen",
        "nothing": "Nichts hier.",
        "more": "Mehr",
        "back": "Zurück",
        "review": "Prüfen",
        "home": "Start",
        "done": "Gespeichert",
        "error": "Das hat nicht geklappt.",
        "votes": "{likes} 👍 · {dislikes} 👎",
        "lang_other": "English",
    },
}

LANGS = tuple(STRINGS)


def pick(cookie: str | None, accept_language: str | None) -> str:
    if cookie in STRINGS:
        return cookie
    for part in (accept_language or "").split(","):
        code = part.split(";")[0].strip().lower()[:2]
        if code in STRINGS:
            return code
    return "en"


def t(lang: str, key: str, **fmt) -> str:
    s = STRINGS.get(lang, STRINGS["en"]).get(key) or STRINGS["en"].get(key, key)
    return s.format(**fmt) if fmt else s
