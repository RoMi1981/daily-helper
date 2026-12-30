# Notizen — Hilfe

Langform-Notizen mit Monospace-Editor, Volltextsuche innerhalb der Notiz und optionaler Verschlüsselung.

## Notiz erstellen

**+ Neue Notiz** anklicken und **Betreff** (Pflichtfeld) sowie **Text** eingeben.

## Bearbeiten

Notiz öffnen und den Text doppelklicken, oder **Bearbeiten** anklicken. Beim Doppelklick steht der Cursor an der geklickten Stelle; **Bearbeiten** nutzt die eingestellte Scroll-Position.  
Der Editor speichert automatisch, wenn der Fokus das Formular verlässt.

## Suche innerhalb der Notiz

Suchleiste oben in der Detailansicht nutzen, um Treffer hervorzuheben. Mit **Enter** / **Shift+Enter** durch Treffer navigieren.

## Verschlüsselung

Beim Erstellen oder Bearbeiten **Text verschlüsseln** aktivieren. Der Text liegt im Daten-Repository mit dem Schlüssel der App verschlüsselt, dort kann ihn niemand lesen. Die App selbst zeigt ihn ohne Passwortabfrage an. Erfordert eine `SECRET_KEY`-Umgebungsvariable.

## Einstellungen

Unter **Einstellungen → Notizen** konfigurierbar:

- **Scroll-Position** — wo der Cursor beim Öffnen einer Notiz landet (Anfang / Ende); ein Doppelklick auf den Text übersteuert das und springt an die geklickte Stelle
- **Zeilennummern** — Zeilennummernspalte im Editor ein-/ausblenden
