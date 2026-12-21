// Maps the utility classes in the templates onto the dark "Gallery" palette.
// The names are from the first, light design: `bg-white` is a raised surface,
// `border-black` a hairline, `text-black` the main ink.
const surface = {
  white: "#24272c", paper: { DEFAULT: "#1e2024", warm: "#2b2e34" },
  ink: { DEFAULT: "#17181b", soft: "#24272c" },
  crawl: { DEFAULT: "#ffe81f", light: "#45432c", dark: "#ffe81f" },
  gray: { 50: "#22252a", 100: "#2b2e34", 200: "#3a3e46", 300: "#454a54" },
  red: { 50: "#3a2021", 100: "#3a2021", 200: "#5a2a2a", 500: "#a5302a", 600: "#b83a33", 700: "#a5302a" },
  green: { 50: "#1c3125", 100: "#1c3125" },
  yellow: { 50: "#37341f", 100: "#37341f", 200: "#4a4526" },
};
const text = {
  black: "#f1f1ee", white: "#ffffff", paper: "#f1f1ee", ink: "#f1f1ee",
  crawl: { DEFAULT: "#f1f1ee", dark: "#e4e3da", light: "#e4e3da" },
  gray: { 400: "#8f939b", 500: "#a6a8ad", 600: "#a6a8ad", 700: "#c9cbd0", 800: "#dcdde0", 900: "#f1f1ee" },
  red: { 300: "#ffb3aa", 700: "#ff9f95", 800: "#ffb3aa", 900: "#ffb3aa" },
  green: { 600: "#8fd6a3", 800: "#8fd6a3" }, yellow: { 900: "#f3e08a" },
};
const border = {
  DEFAULT: "#454a54",
  black: "#3a3e46", paper: "#3a3e46", crawl: "#8a8037",
  gray: { 200: "#303237", 400: "#454a54" }, red: { 700: "#a5302a" }, green: { 700: "#3d7a52" },
};
tailwind.config = {
  theme: {
    extend: {
      backgroundColor: surface, textColor: text, borderColor: border, divideColor: border,
      ringColor: { crawl: { DEFAULT: "#ffe81f", light: "#ffe81f" }, red: { 700: "#ff9f95" } },
      borderWidth: { 2: "1px", 4: "1px" },
      borderRadius: { "2xl": "12px", "3xl": "14px" },
      fontFamily: { display: ["Figtree", "system-ui", "sans-serif"] },
      fontSize: { xs: ["0.8125rem", "1.15rem"] },
    },
  },
};
