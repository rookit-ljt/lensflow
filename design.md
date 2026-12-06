# Design: 灵感工场 (LensFlow)

The locked system. Every Hallmark run reads this first and pages share it. Change it on purpose; the file is the rule.

## System
- Genre: atmospheric
- Shape of the first page: Ecosystem Index
- Theme: Bloom
- Axes: light/grotesk-sans/warm · posture: committed

## Tokens
`apps/web/app/tokens.css` is the source of truth. The roles:
```css
:root {
  --color-paper: oklch(97% 0.010 72);
  --color-paper-2: oklch(94.6% 0.013 70);
  --color-paper-3: oklch(91.5% 0.016 66);
  --color-sheet: oklch(98.7% 0.007 78);
  --color-ink: oklch(21% 0.024 40);
  --color-ink-2: oklch(31% 0.022 46);
  --color-muted: oklch(49% 0.02 56);
  --color-rule: oklch(88% 0.014 64);
  --color-accent: oklch(53% 0.145 36);
  --color-accent-2: oklch(66% 0.10 55);
  --color-accent-ink: oklch(98.5% 0.008 72);
  --color-focus: oklch(53% 0.145 36);
  --font-display: "Ranade", "PingFang SC", "Noto Sans SC", "Microsoft YaHei", ui-sans-serif, system-ui, sans-serif;
  --font-body: var(--font-display);
  --font-outlier: "Gambarino", Georgia, serif;
  --radius-card: 18px;
  --radius-pill: 999px;
  --rule-hair: 1px;
  --shadow-card: 0 1px 2px oklch(21% 0.024 40 / 0.06), 0 18px 36px -18px oklch(21% 0.024 40 / 0.26);
}
```
The spacing scale, type scale, grid tokens, lane tones, easings, and durations live in `apps/web/app/tokens.css`.

## Controls
- Primary: domed terracotta rubber cap (`--rubber` in `--bezel` or `--color-accent`) · `--radius-pill` / `--radius-card` · 48px on marketing pages, 32–40px in studio/app screens
- Secondary: `--color-sheet` pill with `--shade-1` ring and top highlight, or `--umber` pill · same radius and height

## Motion
- Character: calm; one reveal at most on the landing page; studio and dashboard use state-only `--dur-micro` / `--dur-short` transitions; under `prefers-reduced-motion: reduce` everything resolves at once.

## Exports
`apps/web/app/tokens.css` mapped into Tailwind v4 / shadcn variables inside `apps/web/app/globals.css`.
