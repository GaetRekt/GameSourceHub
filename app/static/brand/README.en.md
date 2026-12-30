# Visual identity

[Français](README.md) · **English**

GameSourceHub's symbol is an open "G" whose bar ends in a central dot, the hub. A source comes in through the opening. It carries the project's idea: sources converging into a shared catalogue.

| File | Use | Format |
| --- | --- | --- |
| `icon.svg` | Favicon, interface sidebar, square uses | viewBox 512 × 512, built-in background |
| `icon-512.png` | Gitea repository avatar, social images | 512 × 512 px, rendering of `icon.svg` |
| `logo.svg` | README banner | viewBox 1280 × 400, built-in dark background |

## Palette

| Role | Colour |
| --- | --- |
| Background | `#0a1220` → `#121c2e` |
| Mint | `#5ef2c4` |
| Sky blue | `#4aa8ff` |
| Violet | `#8b7cff` |
| Light text | `#f4f8fc` |
| Secondary text | `#9fb3c8` |

The gradient runs from mint to violet, through blue.

## Rules

- The symbol only uses native SVG shapes, without fonts or external resources. The banner uses the font of the system displaying it (Inter, Segoe UI, Roboto, Helvetica or Arial).
- Keep the proportions and a margin around the symbol. The symbol stays readable down to 16 px.
- To regenerate the avatar: `rsvg-convert -w 512 -h 512 icon.svg -o icon-512.png`.
- The logo identifies this project. It certifies no third-party file and grants no trademark or code licence.
