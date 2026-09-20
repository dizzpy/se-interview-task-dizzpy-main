// @ts-check
import { defineConfig } from 'astro/config';

// https://astro.build/config
export default defineConfig({
  output: 'static',
  // the repo has one .env at its root, so vite is pointed there rather than duplicating values under dashboard/
  vite: {
    envDir: '..',
  },
});
