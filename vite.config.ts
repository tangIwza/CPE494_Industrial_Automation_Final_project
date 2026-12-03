import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig(({ mode }) => {
  const simulation = mode === 'simulation';
  const target = simulation ? 'http://127.0.0.1:8013' : 'http://127.0.0.1:8014';

  return {
    plugins: [react()],
    server: {
      host: '127.0.0.1',
      port: simulation ? 5174 : 5173,
      strictPort: true,
      proxy: {
        '/api': {
          target,
          changeOrigin: true,
          configure(proxy) {
            proxy.on('proxyReq', (outgoing, incoming) => {
              if (incoming.headers.origin === 'http://' + incoming.headers.host) {
                outgoing.setHeader('origin', target);
              }
            });
          }
        }
      }
    }
  };
});
