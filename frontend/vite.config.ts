import { defineConfig } from "vite";

// O03 ships components and the existing readiness client, with no SPA entry.
export default defineConfig({
  build: {
    lib: {
      entry: { components: "src/components.ts", health: "src/health.ts" },
      formats: ["es"],
      cssFileName: "opsledger",
    },
    rolldownOptions: {
      external: ["react", "react/jsx-runtime", "react-router"],
    },
  },
});
