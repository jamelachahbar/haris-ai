import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';
import packageJson from './package.json' with { type: 'json' };

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '');

  // Split allowed hosts by comma, filter out empty strings
//   const allowedHosts = (env.VITE_ALLOWED_HOSTS || 'http://localhost:5173')
//     .split(',')
//     .map(h => h.trim())
//     .filter(Boolean);

  return {
    plugins: [react()],
    define: {
      __APP_VERSION__: JSON.stringify(packageJson.version),
    },
    build: {
      assetsInlineLimit: (filePath) => /\.(woff2?|ttf|otf)$/i.test(filePath) ? false : undefined,
      rolldownOptions: mode === 'production'
        ? {
          output: {
            minify: {
              compress: {
                treeshake: {
                  manualPureFunctions: ['console.log', 'console.debug', 'console.info'],
                },
              },
            },
          },
        }
        : undefined,
    },
    server: {
      allowedHosts: true,
      proxy: {
        '/api': {
          target: env.VITE_BACKEND_URL || 'http://127.0.0.1:8080',
          changeOrigin: true,
        },
        // Backend health lives outside /api; the UI reads demo_mode from it.
        '/health': {
          target: env.VITE_BACKEND_URL || 'http://127.0.0.1:8080',
          changeOrigin: true,
        },
      },
    },
  };
});
