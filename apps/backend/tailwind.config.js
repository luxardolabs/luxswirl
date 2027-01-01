// The shades of the chosen palette under Tailwind's own names, which the pages that write a hue
// draw with: green is its teal, red its coral, yellow its gold, slate its deeper neutral.
const teal = { 200: '#a5f3e4', 300: '#5eead4', 400: '#2dd4bf', 500: '#14b8a6', 600: '#0d9488', 700: '#0f766e', 800: '#115e59' };
const coral = { 200: '#ffd2ca', 300: '#ffb0a3', 400: '#ff8b7b', 500: '#ff5d4a', 600: '#e2402e', 700: '#c22f1f', 800: '#8f2217', 900: '#5c1710' };
const gold = { 200: '#fdeea8', 300: '#fde047', 400: '#facc15', 500: '#eab308', 600: '#ca8a04', 700: '#a16207' };

/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./app/templates/web/**/*.html",
    "./app/static/js/**/*.js",
  ],
  darkMode: 'class', // Enable dark mode with class strategy
  theme: {
    extend: {
      colors: {
        // The design tokens (docs/architecture/design-system.md): each is a variable of
        // input.css ("R G B", so that a tint such as /20 works on it), and the macro library
        // draws with nothing else.
        canvas: 'rgb(var(--color-canvas) / <alpha-value>)',
        surface: {
          DEFAULT: 'rgb(var(--color-surface) / <alpha-value>)',
          2: 'rgb(var(--color-surface-2) / <alpha-value>)',
          muted: 'rgb(var(--color-surface-muted) / <alpha-value>)',
        },
        border: 'rgb(var(--color-border) / <alpha-value>)',
        fg: {
          DEFAULT: 'rgb(var(--color-fg) / <alpha-value>)',
          muted: 'rgb(var(--color-fg-muted) / <alpha-value>)',
          subtle: 'rgb(var(--color-fg-subtle) / <alpha-value>)',
        },
        accent: {
          DEFAULT: 'rgb(var(--color-accent) / <alpha-value>)',
          fg: 'rgb(var(--color-accent-fg) / <alpha-value>)',
          text: 'rgb(var(--color-accent-text) / <alpha-value>)',
        },
        focus: 'rgb(var(--color-focus) / <alpha-value>)',
        success: 'rgb(var(--color-success) / <alpha-value>)',
        warning: 'rgb(var(--color-warning) / <alpha-value>)',
        danger: {
          DEFAULT: 'rgb(var(--color-danger) / <alpha-value>)',
          fg: 'rgb(var(--color-danger-fg) / <alpha-value>)',
          text: 'rgb(var(--color-danger-text) / <alpha-value>)',
        },
        green: teal,
        emerald: teal,
        red: coral,
        rose: coral,
        yellow: gold,
        amber: gold,
        slate: { 500: '#5b6d8c', 600: '#33425e', 700: '#26334c' },
        // Brand colors
        brand: {
          50: '#f0f9ff',
          100: '#e0f2fe',
          200: '#bae6fd',
          300: '#7dd3fc',
          400: '#38bdf8',
          500: '#0ea5e9',
          600: '#0284c7',
          700: '#0369a1',
          800: '#075985',
          900: '#0c4a6e',
          950: '#082f49',
        },
        // How a check, an agent or a job is. DEFAULT fills a bar, `text` reads as text; drawn by
        // macros/states.html, and never spent on anything that is no state.
        state: {
          up: { DEFAULT: 'rgb(var(--color-state-up) / <alpha-value>)', text: 'rgb(var(--color-state-up-text) / <alpha-value>)' },
          degraded: { DEFAULT: 'rgb(var(--color-state-degraded) / <alpha-value>)', text: 'rgb(var(--color-state-degraded-text) / <alpha-value>)' },
          down: { DEFAULT: 'rgb(var(--color-state-down) / <alpha-value>)', text: 'rgb(var(--color-state-down-text) / <alpha-value>)' },
          unknown: { DEFAULT: 'rgb(var(--color-state-unknown) / <alpha-value>)', text: 'rgb(var(--color-state-unknown-text) / <alpha-value>)' },
          paused: { DEFAULT: 'rgb(var(--color-state-paused) / <alpha-value>)', text: 'rgb(var(--color-state-paused-text) / <alpha-value>)' },
          maintenance: { DEFAULT: 'rgb(var(--color-state-maintenance) / <alpha-value>)', text: 'rgb(var(--color-state-maintenance-text) / <alpha-value>)' },
        },
        // The same tokens under the names that pages not on the macro library yet use.
        dark: {
          bg: {
            primary: 'rgb(var(--color-canvas) / <alpha-value>)',
            secondary: 'rgb(var(--color-surface) / <alpha-value>)',
            tertiary: 'rgb(var(--color-surface-2) / <alpha-value>)',
          },
          border: 'rgb(var(--color-border) / <alpha-value>)',
          // The "unknown / disabled" state hue. Used as a tint (/10, /20) for
          // badge backgrounds and (/30) for their borders — one name for the
          // neutral that means "no signal", so it can't drift into a bare gray.
          surface: {
            muted: 'rgb(var(--color-surface-muted) / <alpha-value>)',
          },
          text: {
            primary: 'rgb(var(--color-fg) / <alpha-value>)',
            secondary: 'rgb(var(--color-fg-muted) / <alpha-value>)',
            muted: 'rgb(var(--color-fg-subtle) / <alpha-value>)',
          },
        },
      },
      // The library's focus outline is `outline-accent`: it takes the color of `focus`, as the
      // border of the field a keyboard is in does.
      outlineColor: { accent: 'rgb(var(--color-focus) / <alpha-value>)' },
      fontFamily: {
        sans: ['Inter', 'system-ui', '-apple-system', 'sans-serif'],
        mono: ['JetBrains Mono', 'Fira Code', 'monospace'],
      },
      fontSize: {
        '2xs': ['0.625rem', { lineHeight: '0.75rem' }],
      },
      spacing: {
        '18': '4.5rem',
        '88': '22rem',
        '100': '25rem',
        '112': '28rem',
        '128': '32rem',
      },
      animation: {
        'pulse-slow': 'pulse 3s cubic-bezier(0.4, 0, 0.6, 1) infinite',
        'ping-slow': 'ping 2s cubic-bezier(0, 0, 0.2, 1) infinite',
      },
      transitionDuration: {
        '2000': '2000ms',
        '3000': '3000ms',
      },
    },
  },
  plugins: [
    require('@tailwindcss/forms'),
    require('@tailwindcss/typography'),
  ],
}
