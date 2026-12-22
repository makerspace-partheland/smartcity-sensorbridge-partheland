# SmartCity SensorBridge Partheland

[![Home-Assistant-Kompatibilität](https://github.com/makerspace-partheland/smartcity-sensorbridge-partheland/actions/workflows/post-merge-ha-test.yml/badge.svg?branch=main)](https://github.com/makerspace-partheland/smartcity-sensorbridge-partheland/actions/workflows/post-merge-ha-test.yml)

## Sensorwerte aus dem Partheland in Home Assistant

Diese Custom Integration holt Umweltdaten aus dem SmartCity-Netzwerk Partheland in Home Assistant. So landen Messwerte lokaler Stationen im Dashboard und können auch für Automationen genutzt werden.

## Welche Daten die Integration einbindet

Die SensorBridge liest Daten von senseBox:home-Stationen und LoRaWAN-Sensoren aus der Region Partheland. Dazu kommen Medianwerte, die aus mehreren Stationen pro Ort oder für das gesamte Partheland berechnet werden.

## Unterstützte Geräte

Im SmartCity-Netz Partheland deckt SensorBridge vier Gerätegruppen ab. Maßgeblich ist dabei die Zuordnung der Messstelle im Katalog. Auch Selbstbausensoren, die Messdaten per HTTP hochladen, werden unterstützt, sofern sie zu einer dieser Gruppen gehören. Die [API-Dokumentation zum Messdaten-Upload](https://api-docs.makerspace-partheland.de/#/Ingest/uploadMeasurements) beschreibt, wie du die Daten übermittelst.

| Gerätegruppe | Beispiele für Messwerte |
| --- | --- |
| senseBox:home-Stationen | Lufttemperatur, relative Luftfeuchte, Luftdruck, Feinstaub (PM10 und PM2.5), Beleuchtungsstärke, UV-Intensität und Lautstärke |
| Temperaturmessstellen | Luft-, Wasser- und Bodentemperatur |
| Wasserstandsmessstellen | Wasserstand und Wassertiefe |
| Boden- und Blattsensoren | Bodenfeuchte, Bodentemperatur, Bodenleitfähigkeit, Blattfeuchte und Blatttemperatur |

Die Messwerte, die eine Station liefert, hängen von ihrer Ausstattung ab. Beispielsweise zählt eine senseBox mit zusätzlichem Windsensor weiterhin zur Gruppe der senseBox:home-Stationen.

Messstellen mit unbekanntem Gerätetyp stehen nicht zur Neuauswahl bereit. In SensorBridge kannst du eigene MQTT-Topics nicht direkt eintragen.

Du kannst neben einzelnen Messstellen auch [Mediane und Zusatzquellen](#integrationsoptionen) auswählen.

## Was vorher installiert sein muss

- Python 3.14.2 oder neuer
- Home Assistant 2026.12.3 oder neuer
- Internetverbindung

## Installation über den Home Assistant Marketplace

1. [Verbinde dein GitHub-Konto mit Home Assistant](https://www.home-assistant.io/integrations/marketplace/#connecting-github).
2. Öffne **Einstellungen** → **Marketplace** und wähle **Über Link hinzufügen**.
3. Gib `https://github.com/makerspace-partheland/smartcity-sensorbridge-partheland` ein und wähle **Hinzufügen**.
4. Öffne **SmartCity SensorBridge Partheland** im Marketplace und wähle **Installieren**.
5. Folge der Einrichtung. Öffnet sie sich nicht automatisch, füge die Integration unter **Einstellungen** → **Geräte & Dienste** hinzu.

## Manuelle Installation

1. Lade auf der [Release-Seite](https://github.com/makerspace-partheland/smartcity-sensorbridge-partheland/releases) das Archiv **Source code (zip)** der aktuellen Version herunter und entpacke es.
2. Öffne das Home-Assistant-Konfigurationsverzeichnis, in dem sich `configuration.yaml` befindet. Kopiere den Ordner `sensorbridge_partheland` aus dem Archiv in das Unterverzeichnis `custom_components`. Lege dieses bei Bedarf an. Anschließend befindet sich die Datei `manifest.json` unter `custom_components/sensorbridge_partheland/manifest.json`.
3. Starte Home Assistant neu. Öffne **Einstellungen** → **Geräte & Dienste** → **Integration hinzufügen** und wähle **SmartCity SensorBridge Partheland**.

## Nach der Installation

DWD und GeoBox sind optionale Zusatzquellen. Für die Einrichtung wählst du mindestens eine Messstelle oder einen Median aus dem SmartCity-Netz Partheland aus.

SensorBridge zeigt die Messstellen aus dem Katalog des SmartCity-Netzes Partheland mit ihren öffentlichen Namen an. Die verfügbaren Mediane sind in der Integration hinterlegt. Zu Beginn ist keine Messquelle ausgewählt. Alle vier Schalter unter **Zusätzliche Datenquellen** sind ausgeschaltet. Die [Tabellen unter Integrationsoptionen](#integrationsoptionen) beschreiben die Auswahllisten und Schalter.

1. Wähle **Messquelle suchen** und gib im Feld **Suchbegriff** einen Teil des Ortsnamens, des Messstellennamens, der ID oder des Typs ein, etwa „Naunhof“. Über **Alle Messquellen anzeigen** gelangst du ohne Suchbegriff zur Auswahl.
2. Wähle die gewünschten Quellen aus und gehe auf **Weiter**. Deine Auswahl bleibt erhalten, wenn du über **Weitere Messquellen suchen** zusätzliche Messstellen oder Mediane hinzufügst. Unter **Zusätzliche Datenquellen** kannst du die DWD- und GeoBox-Quellen aktivieren.
3. Wähle **Einrichtung abschließen**. SensorBridge prüft die Verbindung und legt nach erfolgreicher Prüfung den Integrationseintrag mit deiner Auswahl an.

## Integrationsoptionen

Öffne unter **Einstellungen** → **Geräte & Dienste** die Integration **SmartCity SensorBridge Partheland** und wähle beim Integrationseintrag **Optionen**. Im Dialog **Messquellen auswählen** siehst du deine bisherige Auswahl. In den Listen kannst du nach Messquellen suchen, mehrere auswählen und einzelne wieder abwählen.

| Auswahlliste | Verfügbare Messquellen |
| --- | --- |
| **senseBox** | senseBox:home-Stationen mit Umweltmesswerten für einzelne Standorte |
| **Wasserstand** | Messstellen für Wasserstand oder Wassertiefe |
| **Temperatur und Feuchte** | Temperaturmessstellen sowie Boden- und Blattsensoren |
| **Weitere Messquellen** | Messquellen ohne passende Gerätegruppe. Diese Liste erscheint nur, wenn solche Quellen zur Auswahl stehen. |
| **Mediane** | Medianwerte aus mehreren Messstellen für einen Ort oder das gesamte Partheland |

Die vier Schalter für Zusatzquellen kannst du einzeln aktivieren oder deaktivieren.

| Schalter | Daten der Zusatzquelle |
| --- | --- |
| **Pollenflug (DWD, Tiefland Sachsen)** | Erwartete Belastung durch acht Pollenarten heute, morgen und übermorgen |
| **Niederschlag (DWD, Brandis)** | Niederschlagsmenge in Brandis für die letzte Stunde und den laufenden Tag |
| **Niederschlag (DWD, Belgershain)** | Niederschlagsmenge in Belgershain für die letzte Stunde und den laufenden Tag |
| **Agrarwetter (GeoBox, Brandis)** | Lufttemperatur, Luftfeuchte, Niederschlag, Globalstrahlung und Windgeschwindigkeit in Brandis |

Mindestens eine Messstelle oder ein Median muss ausgewählt bleiben. Mit **Speichern** übernimmt SensorBridge die Änderungen. Schließt du den Dialog ohne zu speichern, bleibt die bisherige Auswahl erhalten.

## Sensoren und Funktionen

### Messstellen und Mediane

Für jede ausgewählte Messstelle fasst Home Assistant die Sensoren unter einem Gerät zusammen. Die [Geräteübersicht](#unterstützte-geräte) zeigt Beispiele für die jeweilige Ausstattung. Je nach Messstelle kommen etwa die Gehäusetemperatur oder Höchstwerte für Lautstärke und Feinstaub hinzu.

Home Assistant zeigt jeden ausgewählten Median als eigenen Dienst an. Die sieben Messwerte sind Temperatur, Luftfeuchte, Luftdruck, Beleuchtungsstärke, Lautstärke und die Feinstaubkonzentrationen für PM10 und PM2.5.

### Gerätestatus

Unter **Diagnose** zeigt der **Gerätestatus** für jede Messstelle und jeden Median, ob SensorBridge Messwerte empfängt.

| Zustand | Bedeutung |
| --- | --- |
| **Online** | Das Abonnement ist aktiv und der letzte Messwert liegt innerhalb der [Inaktivitätsfrist](#wann-gelten-messwerte-als-veraltet). |
| **Unbekannt** | Das Abonnement ist bestätigt. Der erste Messwert steht noch aus und die Frist läuft. |
| **Veraltet** | Das Abonnement ist aktiv, aber innerhalb der Frist ist kein Messwert eingetroffen. |
| **Offline** | Die MQTT-Verbindung ist unterbrochen oder das Abonnement für diese Quelle ist nicht aktiv. |

In den Attributen siehst du unter **MQTT verbunden** den Verbindungsstatus und unter **Inaktivitätsgrenze (Minuten)** die Frist für diese Quelle. **Zuletzt gesehen** zeigt an, wie lange der letzte Empfang zurückliegt. Bei Messstellen mit Standortdaten findest du hier auch **Breitengrad** und **Längengrad**.

### Pollenflug im Tiefland Sachsen

Der Deutsche Wetterdienst (DWD) liefert Vorhersagen für Hasel, Erle, Esche, Birke, Gräser, Roggen, Beifuß und Ambrosia. Der Sensor jeder Pollenart zeigt die erwartete Belastung für heute. Die Vorhersagen für die nächsten beiden Tage findest du in den Attributen **DWD-Stufe morgen** und **DWD-Stufe übermorgen**.

### Niederschlag und Agrarwetter

Die DWD-Stationen in Brandis und Belgershain sowie GeoBox in Brandis stellen zwei Niederschlagswerte in Millimetern bereit. **Niederschlag letzte Stunde** erfasst die Menge der vergangenen Stunde, **Niederschlag heute** die Summe seit Mitternacht. Beim DWD findest du den Zeitpunkt der letzten Messung als Attribut beider Sensoren.

GeoBox liefert zusätzlich **Lufttemperatur**, **Relative Luftfeuchte** und **Windgeschwindigkeit**. **Globalstrahlung letzte Stunde** gibt die Sonnenenergie an, die in der letzten abgeschlossenen Stunde auf einen Quadratmeter gefallen ist (Wh/m²). Der Diagnosesensor **Letzte Messung** zeigt den Messzeitpunkt der Station.

### Diagnosedaten herunterladen

Am Integrationseintrag kannst du eine JSON-Datei mit Diagnosedaten herunterladen. SensorBridge führt darin die Konfigurationsversion, den Zustand des Eintrags sowie die Anzahl der ausgewählten Messstellen und Mediane auf. Bei geladener Integration siehst du zudem den MQTT-Verbindungsstatus, die Anzahl bestätigter Abonnements und für jede Quelle den Empfangsstatus und die Inaktivitätsfrist in Sekunden. Für aktivierte Zusatzquellen zeigt die Datei, ob der letzte Abruf erfolgreich war.

SensorBridge gibt dabei keine Messstellennamen, Stations-IDs, Koordinaten, MQTT-Topics oder Messwerte aus. Home Assistant ergänzt eigene Systeminformationen.

## Aktualisierung der Messwerte

SensorBridge übernimmt neue Messwerte der ausgewählten Messstellen und Mediane, sobald sie über MQTT eintreffen. Die Messquellen senden in unterschiedlichen Abständen. Alle 30 Sekunden prüft SensorBridge die MQTT-Verbindung und die Abonnements. Dabei fragt die Integration keine Messwerte ab.

Alle 15 Minuten prüft SensorBridge im Katalog, ob für die ausgewählten Messstellen neue Sensoren verfügbar sind. Diese Sensoren fügt die Integration automatisch hinzu. Neue Messstellen wählst du selbst aus.

### Wann gelten Messwerte als veraltet?

Bei aktivem MQTT-Abonnement zählt die Zeit seit dem letzten empfangenen Messwert. Liegt noch kein Messwert vor, beginnt die Frist mit der Bestätigung des Abonnements.

| Messquelle | Frist ohne neuen Messwert |
| --- | --- |
| senseBox | 15 Minuten |
| Parthe 1 und Parthe 2 | 90 Minuten |
| Übrige Messstellen und Mediane | 30 Minuten |

Verstreicht die Frist ohne neuen Messwert, wechselt der **Gerätestatus** auf **Veraltet**. Home Assistant zeigt die Messwerte der betroffenen Quelle dann als **Nicht verfügbar** an.

### Wie oft werden Zusatzquellen abgefragt?

SensorBridge ruft die Daten der aktivierten Zusatzquellen beim Start der Integration ab. Danach ruft SensorBridge die Pollenflugvorhersage des DWD stündlich ab, die Niederschlagsdaten des DWD und das Agrarwetter von GeoBox alle 15 Minuten.

## Beispiele für Automationen

Beide Beispiele sind für `automations.yaml` vorgesehen. Du kannst sie einzeln oder gemeinsam an die vorhandene Liste anhängen. Ersetze die Entitäts-IDs durch die IDs aus deiner Installation. Du findest sie unter **Einstellungen** → **Geräte & Dienste** → **Entitäten**. Die Schwellenwerte kannst du anpassen.

### Klinga: Innenbeleuchtung bei nachlassendem Tageslicht

Für die [tageslichtabhängige Innenbeleuchtung in Klinga](https://makerspace-partheland.de/projekte/smart-city/praxisbeispiele/#tageslichtabh%C3%A4ngige-innenbeleuchtung-beispiel-klinga) brauchst du den Median Klinga und eine dimmbare Lampe. Sinkt die Beleuchtungsstärke im Freien unter 100 Lux, erhöht Home Assistant die Helligkeit der eingeschalteten Lampe einmalig um 20 Prozentpunkte. Eine ausgeschaltete Lampe bleibt aus.

```yaml
- alias: "Klinga: Wohnzimmer bei wenig Tageslicht aufhellen"
  triggers:
    - trigger: numeric_state
      entity_id: sensor.median_klinga_beleuchtungsstaerke
      below: 100
  conditions:
    - condition: state
      entity_id: light.wohnzimmer
      state: "on"
  actions:
    - action: light.turn_on
      target:
        entity_id: light.wohnzimmer
      data:
        brightness_step_pct: 20
```

### Belgershain: Den Keller lüften

Für die [Kellerentlüftung in Belgershain](https://makerspace-partheland.de/projekte/smart-city/praxisbeispiele/#kellerentl%C3%BCftung-beispiel-belgershain) brauchst du den Median Belgershain sowie einen Temperatur- und Feuchtesensor im Keller. Beide Temperaturwerte müssen in °C und beide Werte der relativen Luftfeuchtigkeit in Prozent vorliegen.

Die Automation berechnet aus diesen vier Werten die absolute Luftfeuchtigkeit innen und außen. Sobald die Außenluft pro Kubikmeter mindestens 1 g weniger Wasserdampf enthält als die Kellerluft, zeigt Home Assistant eine Benachrichtigung an. Fehlt ein Messwert, bleibt die Empfehlung aus.

```yaml
- alias: "Belgershain: Lüften im Keller empfehlen"
  triggers:
    - trigger: template
      value_template: >-
        {% set t_aussen = states('sensor.median_belgershain_temperatur') | float(none) %}
        {% set r_aussen = states('sensor.median_belgershain_luftfeuchte') | float(none) %}
        {% set t_keller = states('sensor.keller_temperatur') | float(none) %}
        {% set r_keller = states('sensor.keller_luftfeuchtigkeit') | float(none) %}
        {% macro absolut(t, r) -%}
          {{ 216.7 * 6.112 * (r / 100) * e ** (17.62 * t / (243.12 + t)) / (273.15 + t) }}
        {%- endmacro %}
        {{ none not in [t_aussen, r_aussen, t_keller, r_keller]
           and 0 <= r_aussen <= 100 and 0 <= r_keller <= 100
           and (absolut(t_keller, r_keller) | float)
               - (absolut(t_aussen, r_aussen) | float) >= 1 }}
  actions:
    - action: persistent_notification.create
      data:
        notification_id: keller_lueften
        title: "Keller lüften"
        message: "Die Außenluft ist trockener als die Kellerluft. Kurzes Lüften kann Feuchtigkeit abführen."
```

## Bekannte Einschränkungen

### Messstellenauswahl

Du kannst keine Messstellen hinzufügen, die im Katalog als geplant, defekt oder offline verzeichnet sind. Dies gilt ebenfalls, wenn der Zeitpunkt der letzten Meldung fehlt, ungültig ist oder mehr als 30 Tage zurückliegt. Bereits ausgewählte Messstellen bleiben erhalten.

### Erster Messwert

Bis zur ersten Übertragung kann Home Assistant nach der Einrichtung **Unbekannt** anzeigen. Bei einer stündlich sendenden Messstelle kann die Wartezeit bis zu einer Stunde betragen.

### Messverlauf

SensorBridge lädt keine historischen MQTT-Messreihen nach. Nach einem Neustart stellt die Integration die zuletzt gespeicherten Messwerte mit ihrem ursprünglichen Empfangszeitpunkt wieder her. Lücken im Verlauf bleiben bestehen.

### Niederschlag

Fehlen einzelne Messwerte des Deutschen Wetterdienstes (DWD), zeigt Home Assistant für die betroffene Stunden- oder Tagessumme **Unbekannt** an.

### Einrichtung

Du kannst SensorBridge pro Home-Assistant-Instanz nur einmal einrichten. Weitere Messquellen wählst du in den [Integrationsoptionen](#integrationsoptionen) aus.

## Fehlerbehebung

<details>
<summary>Messstellenkatalog nicht erreichbar</summary>

Prüfe auf der [Statusseite des Makerspace Partheland](https://status.makerspace-partheland.de/status/main), ob unter **Dienste** eine Störung gemeldet wird.

- Bei einer Störung warte, bis der betroffene Dienst wieder verfügbar ist.
- Sind alle Dienste grün, prüfe die Internetverbindung von Home Assistant.

Wähle anschließend im Einrichtungsdialog **Katalog erneut laden**.

</details>

<details>
<summary>Eine Messstelle fehlt in der Auswahl</summary>

Wähle bei der Einrichtung **Alle Messquellen anzeigen**, um einen ungeeigneten Suchbegriff als Ursache auszuschließen. Fehlt die Messstelle weiterhin, prüfe die [Voraussetzungen für die Messstellenauswahl](#messstellenauswahl).

</details>

<details>
<summary>Die Einrichtung scheitert an der MQTT-Verbindung oder am Abonnement</summary>

Prüfe, ob Home Assistant eine ausgehende Verbindung zu `mqtt.makerspace-partheland.de` über Port 443 herstellen kann.

Kommt die Verbindung zustande, aber ein Abonnement wird abgelehnt, versuche die Einrichtung zunächst mit einer einzelnen Messquelle. Weitere Quellen kannst du anschließend einzeln über die [Integrationsoptionen](#integrationsoptionen) hinzufügen.

</details>

<details>
<summary>Nach der Einrichtung zeigt der Gerätestatus „Unbekannt“</summary>

Das Abonnement ist bestätigt, aber der erste Messwert steht noch aus. Warte auf die nächste Übertragung. Bei einer stündlich sendenden Messstelle kann das bis zu einer Stunde dauern.

</details>

<details>
<summary>Der Gerätestatus zeigt „Offline“ oder „Veraltet“</summary>

Bei **Offline** öffne den [Gerätestatus](#gerätestatus) und prüfe das Attribut **MQTT verbunden**. Steht dort **Nein**, prüfe die Internetverbindung von Home Assistant. Steht dort **Ja**, lade den Integrationseintrag über das Menü **⋯** neu.

Bei **Veraltet** vergleiche **Zuletzt gesehen** mit der **Inaktivitätsgrenze (Minuten)**. Prüfe, ob andere Messstellen weiterhin aktuelle Werte liefern.

</details>

<details>
<summary>DWD oder GeoBox liefern keine aktuellen Werte</summary>

Prüfe in den [Integrationsoptionen](#integrationsoptionen), ob die betroffene Zusatzquelle aktiviert ist. Kontrolliere beim Pollenflug das Attribut **Stand der Vorhersage**. Beim DWD-Niederschlag findest du **Letzte Messung** in den Sensorattributen, bei GeoBox als eigenen Diagnosesensor.

In den [Diagnosedaten](#diagnosedaten-herunterladen) siehst du, ob der letzte Abruf erfolgreich war.

</details>

<details>
<summary>Ein Messwert erscheint unplausibel</summary>

Vergleiche Messstelle, Messzeitpunkt und Einheit. Prüfe bei abweichenden Temperaturen beispielsweise, ob du die Lufttemperatur oder die Gehäusetemperatur ausgewählt hast.

</details>

## Geräte und Entitäten entfernen

- Über die Geräte-Ansicht: **Einstellungen** → **Geräte & Dienste** → **Geräte** → Gerät öffnen → **⋯** → **Gerät löschen**. Zugehörige Entitäten werden mit entfernt.
- Über die Integrations-Optionen: Integration öffnen → **Optionen** → Gerät oder Median-Entity abwählen → **Speichern**. Beim anschließenden Reload bereinigt die Integration nicht mehr ausgewählte Entitäten und Geräte aus den Registern.

## SensorBridge vollständig entfernen

### Nach einer Marketplace-Installation

1. Gehe unter **Einstellungen** → **Marketplace** auf die Seite **SmartCity SensorBridge Partheland** und wähle **⋯** → **Deinstallieren**.
2. Ist der Integrationseintrag noch vorhanden, bestätige **Löschen und deinstallieren**. Home Assistant entfernt den Eintrag samt zugehöriger Geräte und Entitäten. Der Marketplace löscht die installierten Dateien.
3. Starte Home Assistant neu, sofern du dazu aufgefordert wirst.

### Nach einer manuellen Installation

1. Gehe unter **Einstellungen** → **Geräte & Dienste** auf die Integration **SmartCity SensorBridge Partheland**. Wähle beim Integrationseintrag **⋯** → **Löschen** und bestätige die Entfernung.
2. Öffne das Konfigurationsverzeichnis, in dem `configuration.yaml` liegt. Lösche dort ausschließlich den Ordner `custom_components/sensorbridge_partheland/`.
3. Starte Home Assistant neu.

## Debug-Logs einschalten

Wenn deine `configuration.yaml` bereits einen Abschnitt `logger:` enthält, ergänze dort unter `logs:` den Eintrag für SensorBridge. Andernfalls füge den folgenden Abschnitt ein.

```yaml
logger:
  logs:
    custom_components.sensorbridge_partheland: debug
```

## Übersetzungen prüfen

Öffne in Home Assistant [Einstellungen → Werkzeuge → Aktionen](https://my.home-assistant.io/redirect/tools_actions/), wähle die gewünschte Aktion und führe sie aus. Alle drei Aktionen kommen ohne Ziel und ohne Eingabefelder aus. Die Ergebnisse stehen im Home-Assistant-Protokoll, wenn für `custom_components.sensorbridge_partheland` die Protokollstufe `info` oder `debug` eingestellt ist.

- `sensorbridge_partheland.debug_translations` benötigt einen geladenen SensorBridge-Eintrag. Die Aktion protokolliert die für die eingestellte Sprache geladenen Übersetzungen. Für jeden registrierten SensorBridge-Sensor zeigt sie den übersetzten Namen oder eine Warnung, falls der Name fehlt.
- `sensorbridge_partheland.test_translations` prüft die Namen aller registrierten SensorBridge-Sensoren in der eingestellten Sprache. Dafür muss mindestens ein Sensor registriert sein. Die Prüfung funktioniert auch bei entladenem Eintrag. Gefundene Namen stehen im Protokoll. Fehlen Namen, nennt die Fehlermeldung die betroffenen Entitäten.
- `sensorbridge_partheland.debug_translation_file` funktioniert auch ohne SensorBridge-Eintrag. Die Aktion prüft die mitgelieferte deutsche Datei `de.json` und protokolliert ihren Inhalt sowie die Übersetzungsschlüssel der Sensoren. Fehlt die Datei oder ist ihr Inhalt ungültig, meldet die Aktion einen Fehler.

## Updates

Der Marketplace zeigt neue Versionen unter **Einstellungen** → **Updates** an. Nach einem Update ist ein Neustart nötig.

Bei ortsfesten Messstellen stehen Breitengrad und Längengrad jetzt als Attribute der Diagnoseentität **Gerätestatus** zur Verfügung. Beim Update entfernt SensorBridge den bisherigen Standort-Tracker der Messstelle. Wähle für eine Kartenansicht den Gerätestatus der Messstelle aus. Automationen, die beim Betreten oder Verlassen einer Zone auslösen oder die Anwesenheit des alten Trackers prüfen, müssen überarbeitet werden. Der Gerätestatus beschreibt die Datenübertragung der Station.

Zuletzt erfolgreich getestet mit Home Assistant 2026.12.3.

Bei manueller Installation den Ordner `custom_components/sensorbridge_partheland` vollständig durch den gleichnamigen Ordner der neuen Version ersetzen. Anschließend Home Assistant neu starten. Die Auswahl der Messstellen bleibt erhalten.

## Unterstützung

- **Probleme melden**: [GitHub Issues](https://github.com/makerspace-partheland/smartcity-sensorbridge-partheland/issues)
- **Kontakt**: [Makerspace Partheland](https://makerspace-partheland.de)

## Lizenz

MIT License - du kannst die Integration frei nutzen und anpassen.

---

Die Integration ist Teil des SmartCity-Projekts Partheland. Weitere Informationen stehen auf [makerspace-partheland.de](https://makerspace-partheland.de).
