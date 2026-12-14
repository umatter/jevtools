# The jevtools logo

The j's dot is the elected candidate: code puts forward the candidates, and Jev picks one ("bind, don't write").

| File | Use |
|---|---|
| `jevtools-wordmark.svg`, `jevtools-wordmark-dark.svg` | The name, on light and on dark backgrounds (README header) |
| `jevtools-mark.svg`, `jevtools-mark-dark.svg` | The full mark: the j's blue dot beside two open dots, the candidates it was not. 24 px and up |
| `favicon.svg` | The small form, the j and its dot; switches colours with `prefers-color-scheme` |
| `favicon.ico` | 16, 32 and 48 px, on the navy tile |
| `jevtools-icon.svg`, `jevtools-icon-512.png`, `apple-touch-icon.png` | App icon: the small form on a navy tile |

Colours: ink `#172033` (light `#E8EBF2` on dark), elected blue `#2B50E8` (`#8FA4FF` on dark).

The marks are drawn on a 32-unit grid, so the 32 px favicon is pixel-exact. The wordmark is Instrument Sans SemiBold
(SIL Open Font License 1.1), converted to outlines, with the dot of a dotless j replaced by the blue one; no font file
is shipped. PNG and ICO files are rendered from the SVGs with `rsvg-convert` and ImageMagick.
