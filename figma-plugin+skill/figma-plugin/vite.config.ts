import { defineConfig } from 'vite';
import { viteSingleFile } from 'vite-plugin-singlefile';
import { resolve } from 'path';

// This config builds both the plugin sandbox code and the UI HTML.
// Run `npm run build` to produce dist/plugin.js and dist/ui.html.

export default defineConfig(({ mode }) => {
  // Build the UI (default target)
  if (mode !== 'plugin') {
    return {
      plugins: [viteSingleFile()],
      build: {
        outDir: 'dist',
        rollupOptions: {
          input: resolve(__dirname, 'src/ui.html'),
          output: {
            entryFileNames: '[name].js',
          },
        },
        emptyOutDir: false,
      },
    };
  }

  // Build the plugin sandbox code
  return {
    build: {
      outDir: 'dist',
      emptyOutDir: false,
      lib: {
        entry: resolve(__dirname, 'src/plugin.ts'),
        name: 'plugin',
        fileName: () => 'plugin.js',
        formats: ['iife'],
      },
      rollupOptions: {
        output: {
          extend: true,
        },
      },
    },
  };
});
