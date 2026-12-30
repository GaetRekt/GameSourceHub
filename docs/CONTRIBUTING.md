# Contribuer à GameSourceHub

**Français** · [English](CONTRIBUTING.en.md) · [Projet](../README.md) · [Documentation](README.md)

## Préparer un environnement

Utiliser une copie de développement séparée des données d’instance. Python3.12 est la référence de l’image. Depuis la racine du dépôt :

```bash
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

Une exécution locale doit pointer vers un dossier séparé de toute instance : `GSH_ROOT="$PWD/.local-state" uvicorn app.main:app --host 127.0.0.1 --port 8787`. Ne pas tester sur une installation de production ou y exécuter un reset.

## Préparer une modification

- Décrire le défaut, le comportement attendu et un cas reproductible.
- Préserver IDs, liens, données et réglages existants ; distinguer migration utilisateur et reconstruction d’index dérivé.
- Montrer le comportement obtenu et les gardes nécessaires sur un cas réel. Pour une simple modification de documentation, vérifier liens, commandes et rendu.
- Pour une source : fixtures publiques nettoyées, pagination bornée, erreurs explicites, provenance et maintien du dernier résultat valide. Ne jamais committer cookies, mots de passe ou fichiers de clés.
- Pour un contrat : compatibilité additive, version annoncée, contexte/révision et exemple client. Ne pas certifier un payload ou un runtime sans preuve correspondante.

## Vérifier et proposer

Essayer le changement sur une instance séparée. Contrôler le JavaScript modifié avec `node --check CHEMIN.js`, et examiner l’interface sur desktop et mobile si elle change. Les validations Docker/ARM64, API déployée et émulateur doivent être signalées séparément des essais locaux.

Une proposition de modification indique problème, comportement obtenu, fichiers importants, validations réellement exécutées et limites. Les archives de release ne contiennent que les sources, la documentation et les assets nécessaires ; exclure données, caches, environnements, secrets et sauvegardes.

**Documentation en deux langues.** Chaque document existe en français (`NOM.md`) et en anglais (`NOM.en.md`), avec en tête un lien vers l’autre. Modifier les deux ensemble : chaque jumeau doit exister, citer l’autre et garder les mêmes titres de sections. L’anglais de la console est dans `app/static/i18n_en.js`.

Les outils d’administration d’un serveur particulier restent hors des sources de l’application.
