# Docker Deployment Quick Reference

## Quick Start

```bash
# Clone and setup
git clone https://github.com/Nurb4000/PythonAppFoundry
cd PythonAppFoundry
cp .env.docker.example .env
# Edit .env and set SECRET_KEY! Compose and the app both refuse placeholder values.
# Generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"

# Start with SQLite (default)
docker compose up -d

# Access the application
open http://localhost:5000
```

## Common Commands

```bash
# View logs
docker compose logs -f web

# Restart application
docker compose restart web

# Stop all services
docker compose down

# Remove all data (including database)
docker compose down -v

# Update to latest version
git pull
docker compose build --no-cache
docker compose up -d
```

## Environment Variables

Key variables in `.env`:

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `SECRET_KEY` | **Yes** | — | Security key (change in production!) |
| `DATABASE_URL` | No | SQLite | Database connection string |
| `APP_DEBUG` | No | `false` | Flask debug mode (never enable in production) |
| `LLAMA_CPP_URL` | No | — | llama.cpp server URL |

See `.env.docker.example` for all variables.

### PostgreSQL

The image includes the pinned `psycopg2-binary` driver, so no extra install step
is needed. Set `DATABASE_URL` to any SQLAlchemy-supported PostgreSQL spelling,
for example:

```bash
DATABASE_URL=postgresql://appfoundry:changeme@db:5432/pythonappfoundry
```

`postgresql+psycopg2://` is accepted directly, and the legacy `postgres://`
spelling is rewritten to `postgresql+psycopg2://` when the app reads
`DATABASE_URL`. Alembic reads the running application's normalized URL;
`migrations/alembic.ini` contains no fallback database. The admin migration page
accepts all three forms and verifies that the driver is importable before making
changes.

If you use the bundled `db` service, keep its `POSTGRES_*` values consistent with
`DATABASE_URL`. For an external database, point `DATABASE_URL` at that host and
do not rely on the bundled container.

## Production Checklist

- [ ] Set `SECRET_KEY` to a random 32-byte hex string (startup fails otherwise)
- [ ] Keep `APP_DEBUG=false`
- [ ] Use PostgreSQL instead of SQLite
- [ ] Enable HTTPS with a reverse proxy
- [ ] Set up regular database backups
- [ ] Review and adjust resource limits in `docker-compose.prod.yml`
- [ ] Monitor logs: `docker compose logs -f web`

## Troubleshooting

**Application won't start:**
```bash
docker compose logs web
# Check for configuration errors
```

**Database connection failed:**
```bash
docker compose logs db
# Verify DATABASE_URL and credentials
```

**AI generation not working:**
```bash
docker compose logs llamacpp
# Ensure model is downloaded and endpoint is correct
```

**Port already in use:**
```bash
# Change APP_PORT in .env or docker-compose.yml
```

## Data Persistence

All application data is stored in `./instance/`:
- `data.db` — SQLite database (or PostgreSQL data in `postgres_data` volume)
- `uploads/<tenant-id>/` — User uploaded files, partitioned by tenant (legacy files in the root remain readable)
- `backups/` — Database backups
- `credential.key` — Encryption key for credentials
- `logs/` — Application logs

Back up this directory regularly!

## Security Notes

1. **Never commit `.env` files** — They contain secrets
2. **Use strong `SECRET_KEY`** — Generate with: `openssl rand -hex 32`
3. **Keep images updated** — Pull latest versions regularly
4. **Use PostgreSQL in production** — SQLite is for development only
5. **Enable HTTPS** — Use nginx or Caddy as a reverse proxy

## Resources

- [Docker Documentation](https://docs.docker.com/)
- [Docker Compose Documentation](https://docs.docker.com/compose/)
- [PythonAppFoundry README](../README.md)
- [Admin Guide](../ADMIN_AND_DEVELOPER_GUIDE.md)
