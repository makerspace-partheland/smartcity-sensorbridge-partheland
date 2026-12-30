# Arbeitsregeln für SensorBridge

Vor jedem Commit müssen alle anwendbaren Regeln der [Home Assistant Integration Quality Scale](https://contributors.home-assistant.io/core/quality-scale/rules/) von Bronze bis Platinum erfüllt und am vorgesehenen Stand geprüft sein. Ausnahmen anhand der jeweiligen Regel begründen.

Für Paho gilt die von den unterstützten Home-Assistant-Versionen verwendete Version. Nutzer wählen Messstellen selbst aus. Neue Sensoren einer ausgewählten Messstelle werden automatisch ergänzt.

Vor der Veröffentlichung müssen die eigenen Tests einschließlich Neuinstallation, Update und visueller Abnahme erfolgreich sein. Ein Releaseauftrag endet mit der Veröffentlichung des geprüften Releases.

Für ein stabiles Marketplace-Release im [Freigabeworkflow](.github/workflows/ci.yml) prüfen, dass der zu veröffentlichende Commit den Home-Assistant-Test mit der in `hacs.json` festgelegten Mindestversion und die Marketplace-Validierung bestanden hat.

Eine ausdrücklich beauftragte Marketplace-Vorabversion vom geprüften `dev`-Commit veröffentlichen. Die Version in `manifest.json` muss dem Tag ohne führendes `v` entsprechen. Den Tag auf den geprüften Commit setzen und das GitHub-Release als Vorabversion kennzeichnen. Anschließend Tag-Ziel, Kennzeichnung und die bisherige stabile Version als neuestes stabiles Release prüfen.
