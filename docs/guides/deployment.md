# Settings That Depend on Your Deployment

`./setup.sh` writes these to `.env` for the name you give it, and changes them when you give it another. This page says what they are, and for running more than one stack. To install, see the [Installation guide](../deployment/installation.md).

## The Address

| Setting in `.env`      | What it holds                                                       | Example                                 |
| ---------------------- | ------------------------------------------------------------------- | --------------------------------------- |
| `ALLOWED_HOSTS`        | The names the server answers, without a port. Any other gets 400    | `luxswirl.example.com,luxswirl_server`  |
| `SERVER__CORS_ORIGINS` | The exact address in the browser: scheme, name, and port if not 443 | `["https://luxswirl.example.com:9000"]` |
| `HTTP_PORT`            | The host port nginx listens on, or `address:port`                   | `9000`                                  |

The bundled agent uses the name `luxswirl_server`. After an edit, run `./setup.sh`.

## The Session Cookie, When Apps Share a Name

Browsers scope cookies by host name, not port. Two apps on `apps.example.com:9000` and `apps.example.com:3000` see each other's cookies, so each needs its own cookie name. LuxSwirl's is `luxswirl_session`; two LuxSwirl servers on one name need two:

```bash
SECURITY__SESSION_COOKIE_NAME=luxswirl_staging_session
```

Apps on different names need nothing.

## A Second LuxSwirl on One Machine

Give it a clone of its own, a name and a port:

```bash
git clone https://github.com/luxardolabs/luxswirl.git luxswirl-staging && cd luxswirl-staging
./setup.sh staging.example.com --name staging --port 9443
```

The name keeps its containers (`luxswirl_server_staging`), networks and database apart from the first one's.

## See Also

- [Certificates and reverse proxies](nginx-ssl.md)
- [Settings reference](../reference/settings-reference.md)
- [`.env.example`](../../.env.example)
