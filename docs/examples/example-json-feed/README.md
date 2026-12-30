# Exemple : flux JSON

**Français** · [English](README.en.md)

Extension d’exemple de GameSourceHub. Elle lit un fichier JSON public listant des jeux et
leurs liens, et sert de modèle pour écrire une source : voir [`docs/SOURCES.md`](../../SOURCES.md).
Son fichier `i18n/en.json` donne l’anglais de ses textes pour la console en anglais.

Créer le fichier à importer :

```sh
cd docs/examples/example-json-feed && zip -r ../example-json-feed-1.0.0.gshsource manifest.json plugin i18n README.md README.en.md
```
