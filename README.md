# SmartCity SensorBridge Partheland

## Sensorwerte aus dem Partheland in Home Assistant

Diese Custom Integration holt Umweltdaten aus dem SmartCity-Netzwerk Partheland in Home Assistant. So landen Messwerte lokaler Stationen im Dashboard und können auch für Automationen genutzt werden.

## Welche Daten die Integration einbindet

Die SensorBridge liest Daten von senseBox:home-Stationen und LoRaWAN-Sensoren aus der Region Partheland. Dazu kommen Medianwerte, die aus mehreren Stationen pro Ort oder für das gesamte Partheland berechnet werden.

## Messwerte der senseBox:home-Stationen

- **Temperatur**: Lufttemperatur
- **Luftfeuchte**: relative Luftfeuchte
- **Luftdruck**: atmosphärischer Druck
- **Feinstaub**: PM10- und PM2.5-Werte
- **Beleuchtungsstärke**: Lichtintensität
- **UV-Intensität**: Sonnenstrahlung
- **Lautstärke**: Umgebungsgeräusche

## Messwerte der LoRaWAN-Sensoren

- **Temperatursensoren**: Luft- und Wassertemperaturen
- **Wasserpegel**: Pegelstände von Gewässern

## Was vorher installiert sein muss

- Python 3.14.2 oder neuer
- Home Assistant 2026.11.3 oder neuer
- Internetverbindung

## Installation über den Home Assistant Marketplace

1. [Verbinde dein GitHub-Konto mit Home Assistant](https://www.home-assistant.io/integrations/marketplace/#connecting-github).
2. Öffne **Einstellungen** → **Marketplace** und wähle **Über Link hinzufügen**.
3. Gib `https://github.com/makerspace-partheland/smartcity-sensorbridge-partheland` ein und wähle **Hinzufügen**.
4. Öffne **SmartCity SensorBridge Partheland** im Marketplace und wähle **Installieren**.
5. Folge der Einrichtung. Öffnet sie sich nicht automatisch, füge die Integration unter **Einstellungen** → **Geräte & Dienste** hinzu.

## Manuelle Installation

1. Lade auf der [Release-Seite](https://github.com/makerspace-partheland/smartcity-sensorbridge-partheland/releases) das Archiv **Source code (zip)** der gewünschten Version herunter und entpacke es.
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

## Wenn keine Daten ankommen

- Prüfe, ob die Integration korrekt installiert ist
- Schalte die Debug-Logs ein

## Wenn Werte nicht plausibel wirken

Melde das Problem über GitHub Issues oder über den Kontakt unten.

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

Füge diese Einstellung zu deiner `configuration.yaml` hinzu:

```yaml
logger:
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

Zuletzt erfolgreich getestet mit Home Assistant 2026.12.0.

Bei manueller Installation den Ordner `custom_components/sensorbridge_partheland` vollständig durch den gleichnamigen Ordner der neuen Version ersetzen. Anschließend Home Assistant neu starten. Die Auswahl der Messstellen bleibt erhalten.

## Unterstützung

- **Probleme melden**: [GitHub Issues](https://github.com/makerspace-partheland/smartcity-sensorbridge-partheland/issues)
- **Kontakt**: [Makerspace Partheland](https://makerspace-partheland.de)

## Lizenz

MIT License - du kannst die Integration frei nutzen und anpassen.

---

Die Integration ist Teil des SmartCity-Projekts Partheland. Weitere Informationen stehen auf [makerspace-partheland.de](https://makerspace-partheland.de).
