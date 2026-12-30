# Exemples de déploiement

**Français** · [English](README.en.md) · [Projet](../README.md) · [Installation](../docs/INSTALLATION.md)

Les commandes se lancent depuis la racine du projet. Ces fichiers sont des exemples : ils ne modifient pas une instance déjà installée.

## Docker standard

Le `docker-compose.yml` et le `Dockerfile` sont à la racine du projet :

```bash
docker compose up -d --build
```

Le serveur écoute sur le port 8787. Ses données sont dans `data/` et `exports/`, montés comme volumes. Le conteneur démarre en root, donne ces deux dossiers à l’utilisateur `10001:10001` (`GSH_RUN_AS`) puis abandonne root avant de lancer le serveur.

## Profil ARM64 / machines modestes

```bash
docker compose -f docker-compose.yml -f deployment/compose.arm64.yml config --quiet
docker compose -f docker-compose.yml -f deployment/compose.arm64.yml up -d --build
```

Le premier fichier Compose reste celui de la racine, pour que les chemins de build et de volumes gardent leur base. Ce profil réduit les budgets par défaut (lecteurs, cache d’images) ; il ne remplace pas vos réglages.

## Lancement Python natif

Après préparation de l’environnement Python (`pip install -r requirements.txt`) et des outils nécessaires (Chromium et son pilote, aria2) :

```bash
bash deployment/run.sh
```

Le lanceur rejoint la racine du projet avant de démarrer `bootstrap.py`, même appelé depuis un autre dossier. `GSH_ROOT` choisit un autre dossier d’état ; ne pas pointer un test sur des données de production.

## Exemple systemd

[gamesourcehub.service.example](systemd/gamesourcehub.service.example) suppose `/opt/gamesourcehub`, un utilisateur de service dédié et un environnement Python dans `.venv`. Adapter ces valeurs avant utilisation. Le service lance le même bootstrap par le lanceur ; il n’est pas installé automatiquement.
