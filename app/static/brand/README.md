# Identité visuelle

**Français** · [English](README.en.md)

Le symbole de GameSourceHub est un « G » ouvert dont la barre aboutit à un point central, le hub. Une source arrive par l’ouverture. Il reprend l’idée du projet : des sources qui convergent vers un catalogue commun.

| Fichier | Usage | Format |
| --- | --- | --- |
| `icon.svg` | Favicon, barre latérale de l’interface, usages carrés | viewBox 512 × 512, fond intégré |
| `icon-512.png` | Avatar du dépôt Gitea, images réseau | 512 × 512 px, rendu de `icon.svg` |
| `logo.svg` | Bannière du README | viewBox 1280 × 400, fond sombre intégré |

## Palette

| Rôle | Couleur |
| --- | --- |
| Fond | `#0a1220` → `#121c2e` |
| Menthe | `#5ef2c4` |
| Bleu ciel | `#4aa8ff` |
| Violet | `#8b7cff` |
| Texte clair | `#f4f8fc` |
| Texte secondaire | `#9fb3c8` |

Le dégradé va de la menthe au violet, en passant par le bleu.

## Règles

- Le symbole n’utilise que des formes SVG natives, sans police ni ressource externe. La bannière utilise la police du système qui l’affiche (Inter, Segoe UI, Roboto, Helvetica ou Arial).
- Garder les proportions et une marge autour du symbole. Le symbole reste lisible jusqu’à 16 px.
- Pour régénérer l’avatar : `rsvg-convert -w 512 -h 512 icon.svg -o icon-512.png`.
- Le logo identifie ce projet. Il ne certifie aucun fichier tiers et n’attribue aucune licence de marque ou de code.
