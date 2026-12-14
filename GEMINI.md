# Projekt-Spezifika: `alert-bot`

*(Globale Clean-Code-, Security-, Lint/Test- und Git-Regeln gelten über `~/.gemini/config/GEMINI.md`.)*

- **Schichten:** `src/domain` (Datenmodelle, Enums, Pydantic-KI-Schemata, Exceptions), `src/config` (`AppSettings`), `src/security` (SSRF-Guard inkl. DNS-Rebinding/Redirects, HMAC-Auth, Brute-Force-Schutz), `src/storage` (`SqlExecutor` + `SqlAlertRepository` für SQLite WAL & Turso Hrana v2), `src/detectors` (`weather`, `web_search`, `price_threshold`, `page_change`, `http_api`, `rule_compiler`, `engine`), `src/notifications` (`NotificationChannel`-Protokoll, Resend HTML-E-Mail), `src/worker` (GitHub Actions `check_alerts.yaml` / `cron-job.org`-kompatibel & lokaler Scheduler), `src/ui` (reine Streamlit-Views).
- **Security-Details:** 2-MB-Payload-Größenlimit bei HTTP-Abrufen; E-Mail-Adressen in Logs maskieren (`h***@domain.de`).
- **Versionierung:** Synchron in `src/__version__.py` und `pyproject.toml`.
- **Roadmap-Erinnerung:** Bei passenden Meilensteinen kurz und unaufdringlich den Ausbau weiterer kostenloser Echtzeit-Kanäle über `NotificationChannel` (`src/notifications/channels.py`) vorschlagen: **ntfy.sh**, **Telegram Bot**, **Webhook/Discord/Slack/Home Assistant**.
