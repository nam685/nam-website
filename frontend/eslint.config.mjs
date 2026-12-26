import { createRequire } from "module";

const require = createRequire(import.meta.url);
const nextConfig = require("eslint-config-next");

export default [
  ...nextConfig,
  {
    rules: {
      "no-unused-vars": ["warn", { argsIgnorePattern: "^_" }],
      // TODO: refactor these patterns properly, then remove overrides
      "react-hooks/set-state-in-effect": "warn",
      "react-hooks/refs": "warn",
      // React Compiler diagnostics (we don't run the compiler) — enabled as errors by eslint-config-next 16.4
      "react-hooks/purity": "warn",
      "react-hooks/immutability": "warn",
      "react-hooks/preserve-manual-memoization": "warn",
      "react/no-danger": "warn",
    },
  },
];
