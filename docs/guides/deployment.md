# Settings That Depend on Your Deployment

`./setup.sh` writes these to `.env` for the name you give it. This page is for changing them, and for running more than one stack. To install, see the [Installation guide](../deployment/installation.md).

## The Address

| Setting in `.env`      | What it holds                                                        | Example                                   |
| ---------------------- | -------------------------------------------------------------------- | ----------------------------------------- |
| `ALLOWED_HOSTS`        | The names the server answers, without a port. Any other gets 400     | `luxswirl.example.com,luxswirl_server`    |
| `SERVER__CORS_ORIGINS` | The exact address in the browser: scheme, name, and port if not 443  | `["https://luxswirl.example.com:9000"]`   |
| `HTTP_PORT`            | The host port nginx listens on, or `address:port`                    | `9000`                                    |

Keep `luxswirl_server` in `ALLOWED_HOSTS`: the bundled agent uses that name. After a change, run `./setup.sh`.

## The Session Cookie, When Apps Share a Name

Browsers scope cookies by host name, not port. Two apps on `apps.example.com:9000` and `apps.example.com:3000` see each other's cookies, so each needs its own cookie name. LuxSwirl's is `luxswirl_session`; two LuxSwirl servers on one name need two:

```bash
SECURITY__SESSION_COOKIE_NAME=luxswirl_staging_session
```

Apps on different names need nothing.

## More Than One Stack From One Checkout

An install is one checkout with one `.env`. A second stack is simplest as a second clone. From one checkout, name each environment's file `.env.<name>`, set `ENV=<name>` in it, and pass it every time:

```bash
cp .env.example .env.staging     # set ENV=staging, TAG, the secrets, and the four below
docker compose -p luxswirl-staging --env-file .env.staging run --rm luxswirl_server alembic -c /app/alembic.ini upgrade head
docker compose -p luxswirl-staging --env-file .env.staging --profile nginx up -d
```

`STACK_SUFFIX`, `VOLUME_PREFIX`, `DATA_DIR` and `HTTP_PORT` keep the two apart. Without `VOLUME_PREFIX` both use the same database.

## See Also

- [Certificates and reverse proxies](nginx-ssl.md)
- [Settings reference](../reference/settings-reference.md)
- [`.env.example`](../../.env.example)
