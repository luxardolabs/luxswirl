# Certificates and Reverse Proxies

LuxSwirl is served over HTTPS only: browsers send its session cookie over nothing else. `./setup.sh` starts nginx in front of the server, with a self-signed certificate until you give it yours.

```
browser, agents ──HTTPS──▶ nginx (port 9000) ──▶ server ──▶ TimescaleDB
```

## Your Own Certificate

At install, or at any time after:

```bash
./setup.sh luxswirl.example.com --ssl-dir /etc/ssl/luxswirl
```

The directory holds `fullchain.pem` (the certificate, then any intermediates) and `privkey.pem`.

**Let's Encrypt.** Files in `/etc/letsencrypt/live/` are links that lead out of the directory, so nginx in its container cannot follow them. Copy them at each renewal, with a deploy hook, `/etc/letsencrypt/renewal-hooks/deploy/luxswirl.sh`:

```bash
#!/bin/sh
install -d -m 700 /etc/ssl/luxswirl   # root's alone, so run setup.sh with sudo
cp -L /etc/letsencrypt/live/luxswirl.example.com/fullchain.pem /etc/letsencrypt/live/luxswirl.example.com/privkey.pem /etc/ssl/luxswirl/
docker exec luxswirl_nginx nginx -s reload
```

### Agents and a Private Certificate

An agent on another machine refuses a certificate its machine's authorities did not sign, the self-signed one included. A publicly trusted certificate is the simple answer. With a private authority, give the agent a file of every authority it should trust, yours and the public ones, and name it in `SSL_CERT_FILE`:

```bash
cat /etc/ssl/certs/ca-certificates.crt my-ca.pem > agent-ca.pem
docker run -d ... -e SSL_CERT_FILE=/ca.pem -v "$PWD/agent-ca.pem:/ca.pem:ro" ghcr.io/luxardolabs/luxswirl-agent:2026.12.7
```

The agent's HTTPS checks trust the same file, which is why the public ones belong in it. The bundled agent talks to the server inside Docker and needs none of this.

## Behind Your Own Proxy

**A proxy that runs in Docker** (Traefik, nginx, Caddy, Nginx Proxy Manager). LuxSwirl joins the proxy's network and publishes no port:

```bash
docker network inspect <network>      # the proxy's address on it: IPv4Address
./setup.sh luxswirl.example.com --proxy-network <network> --proxy-from <the proxy's address>
```

Point the proxy at `http://luxswirl_nginx:80`, or `https://luxswirl_nginx:443` for TLS on that hop too. LuxSwirl answers `--proxy-from` alone, and takes the client's address from its `X-Forwarded-For`. So:

- Give the proxy a fixed address on that network (`ipv4_address`), or a restart can lock it out. Have it running when you run setup.
- Have it set `X-Forwarded-For` to the client's address, and pass `Host` on.
- LuxSwirl keeps the address it is given at the first start. `--proxy-address IP` names one, for a proxy that routes by address.

**A proxy on the host itself.** Publish LuxSwirl on loopback, and point the proxy at `https://127.0.0.1:9443` without verifying its self-signed certificate:

```bash
./setup.sh luxswirl.example.com --port 127.0.0.1:9443
```

Then set `SERVER__CORS_ORIGINS=["https://luxswirl.example.com"]` in `.env`, the address people open, and run `./setup.sh`. Where [the agent runs on the host's network](../user-guide/agents.md#an-agent-in-docker), set `LUXSWIRL_SERVER_URL=https://luxswirl.example.com` there too. The proxy arrives as one client, Docker's gateway: to have LuxSwirl see each real one, add to `nginx/conf.d/luxswirl.conf`, inside `server`, `real_ip_header X-Forwarded-For;` and `set_real_ip_from` with the address the proxy shows in `docker logs luxswirl_nginx` (`setup.sh` says when that has changed). Do that only while the port is on loopback, where nothing but this host can reach it.

## When a Change Does Not Work

Setup makes a change to the domain, port, certificate or proxy, and puts the settings before it back if nginx cannot start on it, with nginx's reason. LuxSwirl then runs as it did.

## Changing nginx's Configuration

`nginx/conf.d/luxswirl.conf` is yours: setup makes it once. A later release's setup may bring one of its own lines up to date, only while the file has no directive of yours (comments are kept); otherwise it says what to change and leaves the file alone. After a change:

```bash
docker exec luxswirl_nginx nginx -t && docker exec luxswirl_nginx nginx -s reload
```

A site that names another container (`proxy_pass http://grafana:3000`) reaches it on nginx's own network, so that container joins it: `docker network connect luxswirl_luxswirl-front <container>`.

`nginx/luxswirl.conf.example` is the current template, to compare with after an upgrade.

## Troubleshooting

| What you see                                                       | Why                                                                                                                                        |
| ------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `400 The plain HTTP request was sent to HTTPS port`                | The address starts with `http://`. Use `https://`                                                                                          |
| `400 Invalid host header`                                          | The name is not in `ALLOWED_HOSTS`                                                                                                         |
| `502` from your proxy                                              | `--proxy-from` is not the proxy's address: LuxSwirl closes the connection. `PROXY_FROM` in `.env`                                          |
| `502` from LuxSwirl's nginx                                        | The server is down: `docker compose logs luxswirl_server`                                                                                  |
| `networks have overlapping IPv4` or `Pool overlaps with other one` | Another network took LuxSwirl's range while it was down: run `./setup.sh`, which takes a free one                                          |
| Links an assistant gives over MCP have no port, and open nothing   | The site sends `Host $host`. Write `proxy_set_header Host $host$is_request_port$request_port;` in `nginx/conf.d/luxswirl.conf`, and reload |
| Port already in use                                                | `./setup.sh --port <another>`                                                                                                              |
| An agent logs `certificate verify failed`                          | [Agents and a private certificate](#agents-and-a-private-certificate)                                                                      |
