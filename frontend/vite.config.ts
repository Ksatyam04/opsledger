import { defineConfig } from "vite";

export default defineConfig({
  server: {
    host: "127.0.0.1",
    port: Number(process.env.WEB_PORT ?? 5101),
    strictPort: true,
    proxy: {
      "/api": "http://127.0.0.1:" + (process.env.API_PORT ?? "8101"),
      "/health": "http://127.0.0.1:" + (process.env.API_PORT ?? "8101"),
    },
  },
});
