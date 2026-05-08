# --- Stage 1: Build ---
FROM node:20-slim AS builder

WORKDIR /app

# Hier sagen wir Docker: "Geh in den Unterordner und hol die package.json"
COPY finflow-frontend/package*.json ./
RUN npm ci

# Jetzt kopieren wir den RESTLICHEN Inhalt aus dem Unterordner in unser /app Verzeichnis
COPY finflow-frontend/ .
RUN npm run build

# Dev-Dependencies entfernen
RUN npm prune --production

# --- Stage 2: Production ---
FROM node:20-slim

WORKDIR /app

# Da wir in Stage 1 alles direkt in /app entpackt haben, 
# bleiben die Pfade hier exakt gleich wie vorher.
COPY --from=builder /app/build build/
COPY --from=builder /app/node_modules node_modules/
COPY --from=builder /app/package.json .

EXPOSE 3000
ENV NODE_ENV=production

CMD ["node", "build/index.js"]