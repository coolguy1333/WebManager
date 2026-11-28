FROM node:20-alpine
WORKDIR /app
COPY package.json ./
RUN npm install --omit=dev
COPY . .
# /data is where the app keeps what it must not lose; the app's user must own it.
RUN mkdir -p /data && chown node /data
USER node
EXPOSE 8080
CMD ["node", "server.js"]
