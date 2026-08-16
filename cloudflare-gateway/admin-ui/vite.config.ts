import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    // 本地开发时把 API 代理到 pywrangler dev
    proxy: {
      "/admin/api": "http://127.0.0.1:8797",
      "/health": "http://127.0.0.1:8797",
    },
  },
});
