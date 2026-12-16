import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  // The backend serves the built UI from the Python package.
  build: { outDir: "../omnimaestro/static", emptyOutDir: true },
  // `npm run dev` talks to a running `omnimaestro` on the default port.
  server: { proxy: { "/api": "http://localhost:6868" } },
});
