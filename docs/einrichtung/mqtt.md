# MQTT-Anbindung

Earnie kann Telemetrie und Sollwerte zusätzlich über einen **MQTT-Broker** austauschen. MQTT ist dabei kein eigenes Smarthome-Backend. Es ist ein weiterer Übertragungsweg für dieselben EHAL-Signale, die sonst per HTTP-Push (`/ehal/telemetry/…`) und `status.json` laufen. Das gewählte Backend ([Smarthome-Backend wählen](smarthome-backend-wahl.md)) und die Signalliste auf **EHAL-Com** bleiben unverändert.

Typische Einsätze:

- **LoxBerry mit MQTT-Gateway:** Loxone schickt Werte über das Gateway, Earnie läuft z. B. in einem eigenen Proxmox-Container ([Proxmox LXC](proxmox-lxc.md)).
- **Home Assistant, Node-RED oder ioBroker:** Werte kommen über einen vorhandenen Broker (z. B. Mosquitto).

## Einrichten

1. In der Oberfläche **Daemon Control → Smarthome-Backend** öffnen. Der Bereich erscheint, sobald ein Backend verbunden ist.
2. **MQTT-Broker (optional)** aufklappen.
3. **MQTT aktivieren** anhaken und **Broker-IP / Hostname**, **Port** (Standard 1883), **Benutzername** und **Passwort** eintragen.
4. Optional das **Topic-Präfix** anpassen (Standard `earnie`).
5. Mit **Verbindung testen** prüfen, ob der Broker die Anmeldung annimmt.
6. **Speichern.** Der laufende Optimierer-Dienst übernimmt die Einstellungen innerhalb von etwa 5 Sekunden, ein Neustart ist nicht nötig (siehe [Änderungen übernehmen](#änderungen-übernehmen)).

Ein leeres Passwortfeld behält das gespeicherte Passwort. Zum Entfernen **Gespeichertes Passwort entfernen** anhaken.

Die Einstellungen landen in `config.json` unter `ehal.mqtt`, das Passwort steht in `config/.env` als `EHAL_MQTT_PASSWORD`:

```json
"ehal": {
  "backend": "loxone",
  "mqtt": {
    "enabled": true,
    "host": "192.168.1.20",
    "port": 1883,
    "username": "loxberry",
    "topic_prefix": "earnie"
  }
}
```

Fehlt der Block `ehal.mqtt`, ist MQTT aus. Ist `enabled` gesetzt, aber kein `host` angegeben, bricht das Laden der Konfiguration mit einer Fehlermeldung ab. Dasselbe gilt für einen ungültigen Port oder ein Präfix mit `#`, `+` oder führendem bzw. abschließendem `/`.

## Topics

Alle Topics von Earnie beginnen mit dem Präfix (hier `earnie`); nur zugeordnete fremde Topics nicht. Die EHAL-IDs sind dieselben wie in der Signalliste auf **EHAL-Com** und in den Loxone-Vorlagen.

| Topic | Richtung | Inhalt |
| ----- | -------- | ------ |
| `earnie/telemetry/<EHAL-ID>` | an Earnie | Ein Wert als Text, z. B. `earnie/telemetry/ess.haus.sens_ess_soc` mit `54.5`. Gleiche Regeln wie beim HTTP-Push, auch Einheiten-Suffixe. |
| `earnie/telemetry/heartbeat_smarthome` | an Earnie | Lebenszeichen des Hubs. Zählt wie der HTTP-Heartbeat als Rückmeldung des Hubs. |
| `earnie/request_optimize` | an Earnie | Beliebiger Inhalt löst einen vorgezogenen Optimierungslauf aus. |
| `earnie/status` | von Earnie (retained) | Der komplette Inhalt von `status.json` als JSON. |
| `earnie/setpoint/<EHAL-ID>` | von Earnie (retained) | Je ein Wert aus `status.json`, z. B. `earnie/setpoint/heartbeat_earnie`. Gedacht für Gateways, die ein Topic auf einen Eingang abbilden. |
| `earnie/availability` | von Earnie (retained) | `online` nach dem Verbinden, `offline` beim Beenden oder Verbindungsabbruch (Last Will). |
| beliebiges zugeordnetes Topic | an Earnie | Ein Wert für das zugeordnete EHAL-Signal, siehe [Fremde Topics zuordnen](#fremde-topics-zuordnen-z-b-iobroker). |
| `<Solcast-Zweig>/today_hour_XX_kwh`, `…/tomorrow_hour_XX_kwh`, `…/last_update_iso` | an Earnie | PV-Stundenprognose des LoxBerry-Plugins PV Solcast NG, siehe [PV-Prognose von Solcast](#pv-prognose-von-solcast-loxberry-plugin-pv-solcast-ng). |

Earnie sendet `earnie/status` alle 10 Sekunden. Einzelne `setpoint`-Topics gehen nur bei Änderung raus. Nach jedem (Wieder-)Verbinden sendet Earnie alle Werte erneut.

Für Sollwerte gelten dieselben Regeln wie bei `status.json`, denn beide nutzen denselben Inhalt.

## LoxBerry-MQTT-Gateway

### Telemetrie von Loxone an Earnie

Die Loxone-Vorlagen gibt es auch in einer MQTT-Variante. Sie schicken die Werte per UDP an das LoxBerry-MQTT-Gateway, das sie auf den Topics `earnie/telemetry/<EHAL-ID>` veröffentlicht.

1. **Daemon Control → EHAL-Com → Signalliste → Export** öffnen.
2. Bei **Telemetrie (VO) senden über** die Option **MQTT über das LoxBerry-MQTT-Gateway (UDP)** wählen.
3. **IP-Adresse des LoxBerry** prüfen (vorbelegt mit dem Broker aus **MQTT-Broker (optional)**) und den **UDP-Port des Gateways** eintragen. Der Port steht im LoxBerry unter **MQTT → Gateway** („UDP-In Port“, Standard 11884).
4. ZIP herunterladen und die `VO_Earnie_*.xml` in Loxone Config als Vorlagen für Virtuelle Ausgänge importieren.

Jeder Befehl eines virtuellen Ausgangs sieht so aus:

| Feld | Inhalt |
| ---- | ------ |
| Adresse | `/dev/udp/<LoxBerry-IP>/11884` |
| Befehl bei EIN | `earnie/telemetry/grid.meter.sens_grid_power_active <v.3>` |

Topic und Wert sind durch ein Leerzeichen getrennt. Das Gateway macht daraus eine Nachricht auf dem Topic mit dem Wert als Inhalt. Steht der Wert dagegen im Topic (z. B. die HTTP-Vorlage `/ehal/telemetry/<EHAL-ID>/<v>` an den LoxBerry geschickt), entsteht pro Wert ein neues Topic. Earnie kann diese Werte nicht lesen.

Die MQTT-Vorlagen brauchen keinen Push-Token, die Anmeldung am Broker ersetzt ihn. Der Heartbeat (`heartbeat_smarthome`) und **Earnie_Request_Optimize** (`earnie/request_optimize 1`) sind in denselben Vorlagen enthalten.

### Sollwerte von Earnie an Loxone

Die `VI_Earnie_*.xml` aus demselben Export lesen `status.json` weiterhin per HTTP direkt von Earnie. Das funktioniert unabhängig von MQTT.

Wer die Sollwerte lieber über das Gateway bezieht, abonniert dort `earnie/setpoint/#`. Das Gateway reicht die Werte an den Miniserver weiter und leitet die Namen der virtuellen Eingänge aus den Topics ab. Welche Namen dabei entstehen, zeigt das Gateway in seiner Übersicht der eingehenden Werte.

## Fremde Topics zuordnen (z. B. ioBroker)

Werte, die ein anderes System schon auf den Broker schreibt, kann Earnie direkt lesen, ohne Umweg über Loxone oder ein Skript. Beispiel: Der ioBroker-Adapter für Tesla veröffentlicht den Ladestand unter `ioBroker/tesla-motors/0/<VIN>/charge_state/battery_level`.

**Einrichten:**

1. Unter **Smarthome-Backend → MQTT-Broker (optional)** in der Tabelle **Fremde Topics zuordnen** eine Zeile hinzufügen.
2. **Quell-Topic:** das exakte Topic eintragen (ohne `#` oder `+`).
3. **EHAL-Signal:** das Signal aus der Liste wählen, z. B. `ev.e_auto.sens_evcs_soc_act` für den Ladestand des E-Autos. Die Liste zeigt die lesbaren Signale der konfigurierten Komponenten, wie in der Signalliste auf **EHAL-Com**. Für die [PV-Nebelkorrektur](../konfiguration/batterie-pv.md#pv-nebelkorrektur) die Globalstrahlung der Wetterstation (W/m²) auf `sens_solar_radiation` legen, z. B. `Weather/cur/sr` des LoxBerry-Plugins Weather4Lox.
4. Speichern. Earnie abonniert das neue Topic innerhalb von etwa 5 Sekunden, ohne Neustart.

**So verarbeitet Earnie die Werte:**

- Jeder Wert auf dem Quell-Topic wird geprüft wie `earnie/telemetry/<EHAL-ID>`.
- **Senden nur bei Änderung genügt.** Anders als die Loxone-Vorlagen müssen fremde Topics nicht alle 10 Sekunden wiederholt werden. Earnie verwendet den letzten Wert, solange die Verbindung zum Broker steht, auch wenn er sich tagelang nicht ändert (z. B. der Ladestand eines geparkten Autos).
  - Ein Wert gilt erst nach **7 Tagen** ohne neue Nachricht als veraltet. Dann behandelt Earnie ihn wie einen fehlenden Wert.
  - Ist die Verbindung zum Broker getrennt, verwendet Earnie die Werte noch höchstens 5 Minuten weiter. Änderungen während der Trennung kommen erst nach dem Wiederverbinden an, und nur, wenn das Quellsystem die Werte als *retained* veröffentlicht. Im ioBroker-MQTT-Adapter deshalb „retain“ einschalten.
  - Auch Leistungswerte werden gehalten: Eine gleichbleibende Leistung, die nicht neu gesendet wird, gilt nicht als 0.
  - Die Signalliste zeigt bei solchen Signalen das Alter mit dem Zusatz „(bei Änderung)“.
- Ist ein empfangener Wert zu alt, zeigt **Live-Lesen** den letzten Wert mit dem Status „Lesefehler“ und dem Grund in der Spalte Detail (vorher stand dort irrtümlich „Kein Mapping“).
- Der Wert muss eine **einfache Zahl** sein (z. B. `56`), in der Einheit, die die Signalliste für das Signal zeigt. Earnie rechnet nichts um. Sendet das Quellsystem etwas anderes (z. B. JSON), gilt der Wert als ungültig: Die Signalliste zeigt ihn so an, und das Log meldet es einmal je Topic. Dann im Quellsystem auf einfache Werte umstellen.
- Jedes Topic und jedes Signal darf nur einmal vorkommen. Topics unter dem Earnie-Präfix und das Topic der Preise sind nicht erlaubt.
- Unter der Tabelle zeigt Earnie zu jeder Zuordnung den zuletzt empfangenen Wert. Gibt es ein Signal nach einer Änderung der Komponenten nicht mehr, steht das dort; die Zuordnung dann anpassen.

> **Hinweis:** Die Zuordnung liest nur. Earnie schreibt keine Werte auf fremde Topics, also z. B. kein Ladelimit ins Auto. Gesteuert wird weiter über die Sollwerte (`earnie/setpoint/<EHAL-ID>`).

## Externe Bezugspreise (EKZ)

Earnie kann den Bezugspreis statt aus EPEX aus einer externen Preisreihe über MQTT rechnen. Unterstützt ist das Format des LoxBerry-Plugins für den dynamischen EKZ-Tarif (Topic z. B. `ekz/ems/tariffs/intervals`, Viertelstundenwerte).

**Einrichten:**

1. Unter **Konfiguration → Tarife** einen Benutzertarif für den Bezug anlegen:
   - Typ **Spot** (`spot_hourly`), Land **CH**, Abrechnung je Viertelstunde (Standard),
   - Aufschlag und Abwicklungsgebühr **0**,
   - Preise **ohne** USt, USt **8,1 %**.
2. Unter **Smarthome-Backend → MQTT-Broker (optional)** bei **Externe Bezugspreise** das **Topic der Preise** eintragen und diesen **Benutzertarif** wählen. Speichern; der laufende Dienst abonniert das Topic ohne Neustart. Das Topic lässt sich auch ohne Tarif speichern: dann sammelt Earnie nur die Preise und rechnet noch nicht damit. Ein Tarif ohne Topic ist ein Fehler.
3. Im **Szenarienkonfigurator** diesen Tarif als Bezugstarif des Live-Szenarios wählen.

**So rechnet Earnie:**

- Für diesen Tarif nimmt Earnie je Viertelstunde den EKZ-Wert `chf_per_kwh_sum` (Energie, Netznutzung und Abgaben, ohne USt) an Stelle des EPEX-Preises und schlägt die USt des Tarifs auf.
- Die Netznutzung aus dem Hausprofil kommt bei diesem Tarif **nicht** dazu, weil sie im EKZ-Preis schon enthalten ist. Andere Tarife rechnen unverändert mit EPEX und Netznutzung.
- Das Feld `total_chf` ignoriert Earnie: es addiert eine Monatsgebühr pro Stunde zu einem Preis pro kWh.
- Das Plugin füllt noch nicht veröffentlichte Viertelstunden mit dem letzten Wert auf. Earnie erkennt diese Wiederholung am Ende der Reihe und verwirft sie.
- Haben **alle** Viertelstunden einer Meldung denselben Preis, liefert EKZ keinen dynamischen Tarif, sondern einen Einheitspreis. Earnie übernimmt ihn für Plan und Diagramm, schreibt eine Warnung ins Log und behandelt diese Viertelstunden bei der Wärmepumpe als „ohne dynamische Preise“ (siehe [Komfort-Boost und Sperre](../konfiguration/flexible-verbraucher.md#waermepumpe-ohne-dynamische-preise)). Für die EPEX-Schätzung zählen sie nicht.
- **Fehlende Viertelstunden** (z. B. der nächste Tag vor der Veröffentlichung) schätzt Earnie aus EPEX: `EKZ ≈ a + b × EPEX`, berechnet aus allen Viertelstunden der letzten 21 Tage, für die beide Preise vorliegen. Dafür braucht es mindestens 24 solcher Viertelstunden, also nach dem ersten Empfang einige Stunden Betrieb. Davor bricht die Berechnung mit einer Meldung ab. Wie viele Viertelstunden geschätzt sind, steht im Log.

Unter **MQTT-Broker (optional)** zeigt Earnie, wie viele Viertelstunden gespeichert sind und bis wann die Preise veröffentlicht sind. Die Werte liegen in `runtime/external_import_prices.json`; der Szenario-Explorer nutzt dieselben gespeicherten Preise.

<a id="externe-einspeisepreise-ekz"></a>
### Dynamische Einspeisevergütung

Dieselbe Meldung enthält je Viertelstunde die Vergütung `feed_in_chf_per_kwh`. Earnie liest sie aus demselben Topic; ein zweites Topic ist nicht nötig.

**Einrichten:**

1. Unter **Konfiguration → Tarife** einen Benutzertarif für die Einspeisung anlegen:
   - Typ **Spot** (`spot_hourly`), Land **CH**, Abrechnung je Viertelstunde,
   - Abschlag (`feed_in_fee_factor`), Abwicklungsgebühr und Fixbetrag **0**,
   - USt **0 %**, außer deine Vergütung wird mit USt ausbezahlt.
2. Unter **Smarthome-Backend → MQTT-Broker (optional)** diesen Tarif bei **Benutzertarif für die Einspeisepreise** wählen und speichern.
3. Im **Szenarienkonfigurator** diesen Tarif als Einspeisetarif des Live-Szenarios wählen.

Es gelten die gleichen Regeln wie beim Bezug: Die aufgefüllten Viertelstunden am Ende der Reihe werden verworfen, ein Einheitspreis beim Bezug gilt auch für die Einspeisung derselben Meldung, und fehlende Viertelstunden schätzt Earnie mit einer eigenen Regression aus EPEX (mindestens 24 Viertelstunden mit Einspeisepreis).

## PV-Prognose von Solcast (LoxBerry-Plugin PV Solcast NG)

Earnie rechnet die PV-Prognose standardmäßig mit Forecast.Solar. Forecast.Solar kennt keinen Hochnebel und liegt im Winter in Nebellagen oft weit zu hoch. Das LoxBerry-Plugin [PV Solcast NG](https://wiki.loxberry.de/plugins/pv_solcast_ng/start) holt die Prognose von Solcast und schreibt sie auf den Broker. Earnie kann sie je PV-Anlage statt Forecast.Solar verwenden.

**Einrichten:**

1. Im Plugin MQTT einschalten, die **Stundenwerte** (24 + 24 Felder je System) aktivieren und das **Retain-Flag** setzen. Dann hat Earnie auch nach einem Neustart sofort Werte.
2. Unter **Smarthome-Backend → MQTT-Broker (optional)** in der Tabelle **PV-Prognose von Solcast** eine Zeile je PV-Anlage hinzufügen:
   - **PV-Anlage:** die PV-Anlage des Live-Szenarios (z. B. `dach_sued`).
   - **Solcast-Topic:** der Zweig des Plugins, z. B. `solcast/system_1` für das erste System oder `solcast/sum` für die Summe aller Systeme. Ohne `/` am Ende.
3. Speichern. Der laufende Dienst abonniert den Zweig ohne Neustart.

PV-Anlagen ohne Zeile rechnen weiter mit Forecast.Solar. Hat Earnie mehrere PV-Anlagen, braucht jede ihr eigenes Solcast-System; `solcast/sum` passt nur, wenn Earnie eine einzige PV-Anlage hat.

**So verarbeitet Earnie die Werte:**

- `today_hour_XX_kwh` und `tomorrow_hour_XX_kwh` sind die erwartete Energie der Stunde `XX:00` bis `XX+1:00` Ortszeit. Earnie nimmt sie als mittlere Leistung dieser Stunde (kWh in einer Stunde = kW).
- Die Topics enthalten kein Datum. „Heute“ und „morgen“ bezieht Earnie auf den Tag, an dem die Nachricht ankommt. Retained Nachrichten können noch vom Vortag stammen. Earnie übernimmt sie deshalb erst, wenn `last_update_iso` des Zweigs vom heutigen Tag ist. Sonst wartet Earnie auf die nächste Veröffentlichung des Plugins. Das Plugin veröffentlicht tagsüber alle 15 Minuten.
- Earnie speichert die Werte mit Datum und Stunde in `runtime/solcast_pv_forecast.json`. Ein Neustart verliert also nichts.
- **Fehlende Stunden:** Hat eine Stunde keinen Solcast-Wert, nimmt Earnie dort Forecast.Solar.
  - Liegt die Stunde heute oder morgen, fehlen Daten (z. B. LoxBerry aus oder Plugin ohne Abruf). Earnie schreibt dann eine Warnung ins Log, und unter der Tabelle steht, welche Stunden betroffen waren.
  - Das Plugin liefert nur heute und morgen. Der Planungshorizont reicht bis zum übernächsten Sonnenaufgang, also manchmal in die Nacht nach morgen. Diese Nachtstunden kommen ohne Warnung von Forecast.Solar.
- **Tag mit 0 kWh:** Liefert das Plugin für einen ganzen Tag 0 kWh, ist der Solcast-Abruf fehlgeschlagen; eine echte Prognose ist nie für alle 24 Stunden 0. Earnie prüft deshalb bei jedem Planungslauf (alle 15 Minuten) heute und morgen mit den zuletzt empfangenen Werten: Hat ein Tag alle Stunden und zusammen 0 kWh, rechnet Earnie für diesen Tag mit Forecast.Solar, schreibt eine Warnung ins Log und zeigt den Tag unter der Tabelle. Das gilt auch nachts, damit ein fehlgeschlagener letzter Abruf des Vortags nicht die Planung für den Morgen bestimmt. Ein Tag mit wenig, aber mehr als 0 kWh (z. B. 0,05 kWh bei Nebel) gilt als echte Prognose. Das Plugin ruft Solcast mehrmals am Tag ab; liefert ein späterer Abruf Werte, ist Solcast ab dem nächsten Planungslauf wieder die Quelle für diesen Tag.
- Unter der Tabelle zeigt Earnie je Zuordnung die gespeicherten Stunden, den letzten Solcast-Abruf des Plugins und den letzten Empfang.

> **Hinweis:** Die Ausrichtung der Anlage (kWp, Neigung, Azimut) stellst du bei Solcast bzw. im Plugin ein, nicht in Earnie. Prüfe dort, ob die Angaben zur Anlage im Hausprofil passen.

## Änderungen übernehmen

Der Optimierer-Dienst prüft alle 5 Sekunden, ob `config.json` oder `config/.env` geändert wurden, und übernimmt die gespeicherten MQTT-Einstellungen:

| Geändert | Was Earnie tut |
|---|---|
| Fremde Topics, Topic der Preise, Solcast-Topics | Abonniert neue Topics und beendet entfernte auf der bestehenden Verbindung. Gehaltene Werte bleiben gültig. |
| Broker, Port, Benutzername, Passwort, Topic-Präfix | Trennt die Verbindung und verbindet sich neu. |
| **MQTT aktivieren** an oder aus | Startet bzw. beendet die Verbindung. |

Das Log meldet jede Übernahme („MQTT topics updated without restart …“ bzw. „MQTT broker settings changed — reconnecting …“). Ist eine von Hand geänderte `config.json` ungültig, steht ein Fehler im Log, und Earnie arbeitet mit den bisherigen Einstellungen weiter.

## Verbindungsstatus

Unter **MQTT-Broker (optional)** zeigt die Seite den letzten vom Optimierer-Dienst gemeldeten Zustand: verbunden, getrennt oder abgelehnt (z. B. falsches Passwort). Ist der Broker beim Start nicht erreichbar, startet der Dienst trotzdem und versucht die Verbindung laufend neu (alle 1 bis 60 Sekunden). Jeder Abbruch steht als Fehler im Log.

> **Hinweis:** Earnie sieht nicht, ob ein Abonnent eine retained Nachricht tatsächlich verarbeitet hat. Ob der Hub die Sollwerte übernimmt, zeigt deshalb nur der Heartbeat bzw. die Live-Diagnose auf **EHAL-Com**.

## Einschränkungen

- **Keine Verschlüsselung (TLS):** Die Verbindung läuft unverschlüsselt. Der Broker sollte daher nur im Heimnetz erreichbar sein.
- **Keine Home-Assistant-Discovery:** Earnie legt keine HA-Entities automatisch an.
