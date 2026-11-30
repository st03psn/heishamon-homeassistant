# Integration st03psn/heishamon-homeassistant: Stand und Übergabe

Stand: 29.11.2026. Für jeden, der hier weiterarbeitet (auch eine neue Claude-Session). Nur für den Fork, wird **nicht** ans Original geschickt (der Ordner `docs/` bleibt draußen).

Gegenstück für die Firmware: `docs/FORK-STAND.md` und `docs/UPSTREAM-EINREICHEN.md` im Repo `st03psn/HeishaMon`. Der Plan zum Einreichen beider Repos beim Original steht dort (Abschnitt 5 gilt für diese Integration).

## 1. Was das hier ist

Die Integration (Domain `aquarea`) liest HeishaMon über MQTT und setzt Befehle ab. Der Fork baut auf der Originalversion 2.15.0 (`kamaradclimber/heishamon-homeassistant`) auf und ergänzt sie. Er arbeitet zusammen mit der Firmware aus `st03psn/HeishaMon`, läuft aber auch mit älterer Firmware (neue Themen bleiben dann unbekannt, nichts bricht).

## 2. Zweige und Arbeitsweise

| Zweig | Zweck |
|---|---|
| `main` | Entwicklungs- und Release-Stand des Forks. Alle PRs gehen hierher, Squash-Merge. |
| `claude/tender-cerf-w51p9b` | Der einzige Zweig, auf den die Claude-Session pushen darf; pro Aufgabe neu von `origin/main`. |
| `upstream-api-key-https` | Vorbereitet fürs Original (API-Schlüssel + HTTPS). |
| `master`, `aquarea-parity-pr`, `parity-topics`, `shorter-entity-names`, `v4-readbacks-and-commands`, `cop-debounce` | Frühere Arbeiten, nicht Teil des aktuellen Plans. Vor dem Anfassen mit dem Besitzer klären. |

Ablauf wie in der Firmware (siehe deren `docs/FORK-STAND.md`, Abschnitt 2): Autor-Agent baut einen Entwurfs-PR, ein unabhängiger Prüf-Agent liest den Diff und lässt die Tests laufen, Befunde gehen zurück, CI grün (pytest, hassfest, HACS), Squash-Merge mit `expectedHeadSha`.

Regeln: größere Arbeit erst nach „los“ des Besitzers. Keine persönlichen Daten in diesem öffentlichen Repo (Entity-Namen der Anlage, Räume, Werte, Adressen). Neue Texte kurz; Texte der Oberfläche in `strings.json` = `translations/en.json`, dazu `translations/de.json`.

## 3. Was fertig ist (in `main`)

| PR | Inhalt |
|---|---|
| #2 | Fork-Stand auf die Originalversion 2.15.0 gebracht. Dazu **ein Hub** (ein Abo je Eintrag), **Betriebszustand** (aus, Stillstand, Heizen, Kühlen, Warmwasser, Abtauung, Störung; auch als `hvac_action` der Climate-Entitäten), **Verdichterläufe** (Starts, Laufzeit, kurze Läufe unter 10 min, Abtauungen; bleiben über Neustarts), **„Befehl nicht übernommen“** (Reparaturhinweis und Ereignis `aquarea_command_failed` nach dem letzten Versuch), Diagnose-Download. |
| #3 | Einstellungen **ohne Wirkung** werden abgelehnt (nur M-Serie), Diagnosesensor „Settings without effect“. Regeln als Daten in `logic/dependency_data.py`. |
| #4 | **Änderungsjournal**: wer hat welche Einstellung wann geändert (Ursprung `home_assistant` oder `other`), Sensor „Last setting change“, Ereignis `aquarea_setting_changed`. |
| #5 | **Übersetzung aller Entitätsnamen** (Englisch als Basis, Deutsch). Entity-IDs ändern sich nicht. |
| #6 | Entitäten von Einstellungen ohne Wirkung werden **ausgeblendet** (Option „Hide settings that have no effect“); emulierte Optionsplatine als Teil. |
| #7, #8, #9 | Deutsche Namen und Fehlertexte nach den Handbüchern. |
| #10 | Estrichtrocknung und Fernbedienungs-Temperatur ausblenden, wenn ohne Wirkung. |
| #11 | Änderungen mit Entitätsnamen und lesbaren Werten (`SettingLabels`). |
| #12 | **API-Schlüssel** für die Webanmeldung der Firmware (Option `api_key`, `Authorization: Bearer`), geschwärzt in der Diagnose. |
| #14 | **HTTPS** zur Firmware (Option `use_https`, `cert_fingerprint`): angeheftetes SHA-256-Zertifikat oder CA-Prüfung; nie ein ungeprüfter Modus, nie ein Rückfall auf HTTP. |
| #15 | **Quelle des Firmware-Updates** wählbar (`firmware_source`: `fork` (Standard), `original`, `custom` + `firmware_repository`). Entwicklungsstände (`Alpha-…`) bekommen nie automatisch ein Update. |
| #16 | **Reparaturhinweise** aus dem Zugangsstatus der Firmware (`<prefix>access/login`, `https`, `http_mode`, `fingerprint`): API-Schlüssel nötig, HTTPS-Fingerabdruck nötig oder geändert. Der Fingerabdruck wird nur nach Klick des Besitzers übernommen, vorher prüft HA per TLS-Verbindung, dass das Board wirklich dieses Zertifikat ausliefert. |

Optionen des Eintrags: `entity_management`, `hide_without_effect`, `settings_guard`, `api_key`, `use_https`, `cert_fingerprint`, `firmware_source`, `firmware_repository`; mit #17 dazu `failsafe_heartbeat` und `control_shadow`, `control_room_sensor`, `control_second_room_sensor`, `control_outdoor_sensor`, `control_quiet_mode`, `control_overheat_protection`, `control_run_extension` (Abschnitt 6).

## 4. Aufbau

* `custom_components/aquarea/logic/`: reine Python-Logik **ohne HA-Importe**, jede mit eigenen Tests (`cycles.py`, `state.py`, `journal.py`, `dependencies.py` + `dependency_data.py`; mit #17 `logic/control/`: Regelmodule, Schiedsrichter, Schreibregeln, Befehlsbündel).
* `control.py` (Regelschleife im Schattenmodus), `control_entities.py` (Entitäten der Regelung, Failsafe und Firmware-Info), `firmware.py` (Herzschlag, `failsafe/state`, `info`), `bundle_client.py` (Befehlsbündel senden; noch nicht verdrahtet).
* `hub.py`: ein Abbild der Wärmepumpe (letzte Nutzlast je Thema), Abo auf `<prefix>main/#` und `LWT`.
* `access.py` und `repairs.py`: Zugangsstatus, Reparaturhinweise und Reparaturabläufe.
* `auth.py`: Verbindung zum Board (`board_connection()`: Adresse, HTTPS, Fingerabdruck).
* `update.py`: Update-Entität (Firmware aus Release-Dateien des gewählten Repos), `button.py`: Neustart.
* `definitions/`: Beschreibung aller Entitäten (`values.py`, `arrange.py`, …).
* Tests unter `tests/`, ausführen mit `pytest` (CI: Python 3.14, Home Assistant 2026.10.x; hassfest und HACS-Prüfung zusätzlich).

## 5. Auf dem Home Assistant einspielen

Die Integration wird als Dateiordner eingespielt, nicht über den Marktplatz. **Keine Updates des Originals über den Marktplatz oder HACS einspielen**, sie würden diese Fassung überschreiben.

Im Terminal des Home Assistant:

```bash
set -e
cd /config/custom_components
rm -rf /config/aquarea.vorher && cp -a aquarea /config/aquarea.vorher
rm -rf /config/aquarea.neu && mkdir /config/aquarea.neu
curl -fsSL https://github.com/st03psn/heishamon-homeassistant/archive/refs/heads/main.tar.gz \
  | tar xz --strip-components=3 -C /config/aquarea.neu heishamon-homeassistant-main/custom_components/aquarea
test -f /config/aquarea.neu/repairs.py
rm -rf aquarea && mv /config/aquarea.neu aquarea
echo FERTIG
```

Danach Home Assistant neu starten. Die vorige Fassung bleibt in `/config/aquarea.vorher`.

## 6. In Arbeit: Schritt I4, Regelmodule (Schattenmodus)

Ziel: Die vielen Einzelautomationen einer Anlage (sie schreiben dieselbe Heizkurven-Verschiebung, den Hauptschalter und den Flüstermodus und halten sich nur über Hilfsmarker zurück) werden Module der Integration, mit **einem Schiedsrichter je Stellgröße** und fester Rangfolge: Handeingriff > Sicherheit > Schutz > Komfort > Effizienz > Grundlast.

Erster PR (#17, Entwurf): Gerüst im **Schattenmodus, schreibt nichts** an die Wärmepumpe.

* Reine Logik in `logic/control/` (ohne HA-Importe, Tests in `tests/test_logic_control.py`, `tests/test_bundle.py`):
  * `model.py`: Stellgrößen `shift`, `main_switch`, `quiet` (Stufe + Priorität + Heizregelung als Gruppe), Prioritätsklassen, Vorschlag (Wert oder „keine Meinung“, Klasse, Begründung als Übersetzungsschlüssel mit Platzhaltern).
  * `window.py`: Minimum, Maximum, Mittel über ein Zeitfenster mit Abdeckung; ein nicht gefülltes Raumfenster heißt „keine Meinung“.
  * `modules.py`: `quiet_mode` (Band der gedämpften Außentemperatur = kleinerer Wert aus Mittel und Minimum, Hysterese, optional A/B-Zeitblöcke an der UTC-Epoche, Priorität und Heizregelung an die Stufe gekoppelt), `overheat_protection` (Hauptschalter aus bei warmem Raum, Mindestlaufzeit, höchste Verdichterfrequenz, Mindestpause; die Pause gilt erst, wenn der Schalter wirklich aus gesehen wird), `run_extension` (Schicht 1: Verschiebung + Versatz bei Abschaltgefahr, bis das Raumziel über ein Fenster erreicht ist; optional zweiter Raum), dazu `shift_base` (Grund-Verschiebung, Klasse Grundlast).
  * `arbiter.py`: Auswahl nach Klasse, Handeingriff (Änderung, die die Regelung nicht geschrieben hat) wird für eine einstellbare Zeit gehalten; der Modulwert ohne Handeingriff bleibt sichtbar.
  * `policy.py`: Schreibregeln als Parameter: nicht offline, nicht bei Abtauung, nicht im Direktmodus; Absenkung der Verschiebung nur bei laufendem Verdichter (beobachtet), Anhebung ohne Wartezeit (Simulation; der Mindestabstand zwischen Schreibvorgängen gilt auch für sie), Mindestabstand und Wartezeit vor dem Schreiben.
  * `params.py`: alle Parameter mit allgemeinen Standardwerten (keine Werte einer bestimmten Anlage).
  * `bundle.py`: Befehlsbündel bauen und prüfen (Grenzen der Firmware), Ergebnis lesen.
* HA-Seite: `control.py` (Eingänge, Takt: bei Änderung und jede Minute, `ShadowWriter`; `LiveWriter` ist die noch leere Naht für später), `control_entities.py`, `bundle_client.py` (senden, auf `commands/result` warten, Zuordnung über die id, Zeitüberschreitung; wird noch nicht aufgerufen), `firmware.py` (Herzschlag, `failsafe/state`, `info`).
* Optionen: im ersten Schritt `failsafe_heartbeat` (Standard aus) und „Danach Regelung (Beta) einrichten“; Schritt „Regelung (Beta)“: `control_shadow`, `control_room_sensor`, `control_second_room_sensor`, `control_outdoor_sensor` (leer: Außentemperatur der WP), `control_quiet_mode`, `control_overheat_protection`, `control_run_extension`. Speichern des ersten Schritts behält die Regelungsoptionen.
* Entitäten nur bei eingeschaltetem Schattenmodus, Gerät „HeishaMon control“: Parameter als `number.<prefix>_control_<parameter>` und `switch.<prefix>_control_<parameter>` (Kategorie Konfiguration, bleiben über Neustarts), Diagnosesensoren `sensor.<prefix>_control_shadow_shift`, `…_control_shadow_main_switch`, `…_control_shadow_quiet_mode` (Wert, Modul, Begründung, „würde jetzt schreiben“, alle Vorschläge) und `…_control_status` (letzte Entscheidungen). Das Protokoll der Entscheidungen steht im Diagnose-Download.
* Immer (Gerät HeishaMon): `sensor.<prefix>_failsafe_state` (aus, bereit, ausgelöst, noch nicht bereit) und `sensor.<prefix>_firmware_info` (Version, Board, Modellcode, Fähigkeiten). Ältere Firmware: bleiben unbekannt, nichts bricht.
* Getestet (pytest): jedes Modul mit Grenzfällen, Hysterese, Fenstern, Abtauung, fehlendem Sensor und „Vorschlag nie umgesetzt“; Rangfolge und Handeingriff; Schreibregeln; Bündel-Client (Zeitüberschreitung, fremde id, abgelehnte Befehle, Ablehnung als Ganzes); Optionsablauf, Entitäten, Übersetzungen, Herzschlag an/aus, Firmware-Info; im Schattenmodus kein einziger Publish auf `<prefix>commands/`. Auf einer echten Anlage noch nicht gelaufen.
* **Kein** Modul sind Kick (Anlaufhilfe), PV-Boost-Start und Eskalation: Sie stützen sich auf eine unbewiesene Annahme (ein Shift-Puls startet den Verdichter) und bleiben Experimente.

Danach (Reihenfolge des Plans): Anlagenlernen (Beobachtungen mit Beleg: z. B. „Schreiben der Verschiebung im Stillstand startet den Verdichter“), Karten und Dashboard, dann scharf schalten Modul für Modul; die Automation wird dann **deaktiviert, nicht gelöscht**.

## 7. Nächste Schritte

1. Prüfung und Merge von #17, dann einspielen (Abschnitt 5), Schattenmodus einschalten, Parameter auf die Werte der eigenen Automationen setzen und die Schattenentscheidungen mit dem vergleichen, was die Automationen tun.
2. Offene Punkte vor dem Scharfschalten:
   * Zustand über Neustart und Neuladen: Der Eintrag hat eine Datei (`aquarea_control_state_<entry_id>`, Version 1, Schreiben nach 30 s Verzögerung, beim Entladen und beim Beenden von HA; gelöscht beim Entfernen des Eintrags). Behalten werden: das Band des Flüstermodus, die **Pause des Überheizschutzes (ohne Ablauf, jedes Alter)**, die Haltezeit nach einem Handeingriff (höchstens eine Haltezeit ab dem Neustart) und der Zeitpunkt des letzten Schreibens je Stellgröße. Zeiten in der Zukunft (Uhr zurückgestellt) und Daten falschen Typs oder unbekannter Version werden ignoriert, nie ein Fehler. Warum die Pause ohne Ablauf: Ginge sie verloren, während der Schalter aus ist, bliebe die WP aus, ohne dass jemand einschaltet; ihre Freigabe ist zustandsbasiert (Raum kalt, Sensor weg, draußen kalt, von Hand eingeschaltet). Folge: Nach einem Neustart ist das Raumfenster leer, die Freigabe über den Raum kommt erst, wenn es sich wieder gefüllt hat (`overheat_on_minutes`, standardmäßig 15 min). **Nicht** behalten: die Laufverlängerung (danach übernimmt `shift_base`, sicher bei warmem Raum; ein gehaltener Hub würde bei leerem Fenster zu lange gelten), die Raum- und Außenfenster, `decided`/`decided_since` (die Wartezeit beginnt neu), die erwartete Rückmeldung.
   * Flüstermodus-Zeitprogramm: Die Firmware kennt `SetQuietMode` nur mit 0 bis 3; das Zeitprogramm ist ein eigener Schalter (`SetQuietModeSchedule`, Rückmeldung `Quiet_Mode_Schedule`). Ist es an, hat `quiet_mode` keine Meinung (Begründung `reason_quiet_schedule_on`); unbekannt zählt als aus. Die „4 = Scheduled“ der Auswahl-Entität stammt aus dem Original der Integration und ist für die M-Serie nicht belegt; die Regelung nutzt sie nicht. Beim Besitzer ist das Zeitprogramm aus.
   * Sprachwechsel von Home Assistant greift bei den Begründungstexten erst nach Neuladen.
   * Optionsablauf: Änderungen im ersten Schritt gehen verloren, wenn der Schritt „Regelung (Beta)“ abgebrochen wird (Hinweis steht in der Beschreibung des Schritts).
   * `BundleClient` beim Verdrahten mit dem Eintrag stoppen (`async_attach_to_entry` bzw. `async_stop` an `entry.async_on_unload`).
   * Der Bündel-Client ist nach der Nachprüfung gehärtet (Abo-Rennen beim Stoppen, kein Neustart nach dem Stopp, kein Hängen am Abo: eine Frist für Abo, Senden und Antwort, keine nie abgeholte Exception). Neu: Wer ihn verdrahtet, bekommt `BundleError("not_subscribed")`, wenn nichts gesendet wurde (Ergebnis bekannt), und `BundleTimeoutError`, wenn gesendet wurde und keine Antwort kam (Ergebnis unbekannt).
   * Zeitrückspruch (Uhr wird zurückgestellt): `policy.py` zählt jetzt ab „jetzt“. **Noch nicht** behandelt: Handeingriff-Haltezeit im Schiedsrichter (`override_until`, `expected_until`) und Zeitstempel in den Modulen (z. B. `wanted_off_at`, `near_since`); dort verlängert ein Rückspruch die Haltezeit um den Sprung.
   * Entschieden (Besitzer): kein Ersatz-Referenzraum bei Ausfall des Raumsensors (Überheizschutz tut dann nichts bzw. beendet die Pause), keine maximale Pausendauer des Überheizschutzes (nur der Raum entscheidet), keine Betriebsart-Alternative zum Ausschalten.
   * Offen: Handeingriff von Änderungen trennen, die WP oder HeishaMon selbst machen (echte Eingriffe von Hand müssen weiter zählen; Fälle der Fehlerkennung vom Besitzer abwarten).
3. Scharf schalten Modul für Modul (eigener PR): `LiveWriter` über `BundleClient`, Ergebnis mit den Rückmeldethemen prüfen.
4. Das Anlagenwissen (Beobachtungen mit Beleg) in die Integration übernehmen (Anlagenlernen).
5. Beim Original einreichen: [UPSTREAM-EINREICHEN.md in der Firmware, Abschnitt 5](https://github.com/st03psn/HeishaMon/blob/develop/docs/UPSTREAM-EINREICHEN.md).
