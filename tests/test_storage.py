"""Unit- & Integrationstests für SQLite-Storage, atomares Claiming und Turso-Protokoll."""

from __future__ import annotations

from src.domain.enums import AiBrainTier, CheckOutcome, DetectorType, RuleStatus, TriggerMode
from src.domain.models import AlertEvent, AlertRule, CheckLogEntry, DiscoveredItem, ThresholdSpec
from src.storage.repository import SqlAlertRepository
from src.storage.sqlite_executor import SqliteExecutor
from src.storage.turso_executor import (
    _decode_turso_cell,
    _encode_turso_arg,
    normalize_turso_pipeline_url,
)


def _sample_rule(rule_id: str = "r1", next_check_at: str = "2026-11-07T10:00:00+00:00") -> AlertRule:
    return AlertRule(
        id=rule_id,
        title="Mietwohnungen Freiburg",
        user_prompt="Neue 3-Zimmer-Wohnung in Freiburg",
        detector_type=DetectorType.WEB_SEARCH,
        status=RuleStatus.ACTIVE,
        search_query="3 Zimmer Wohnung Freiburg",
        threshold=ThresholdSpec(target_value=1200.0, unit="€"),
        trigger_mode=TriggerMode.EVERY_NEW_ITEM,
        check_interval_minutes=15,
        next_check_at=next_check_at,
        created_at="2026-11-07T09:00:00+00:00",
        updated_at="2026-11-07T09:00:00+00:00",
    )


class TestSqlAlertRepository:
    def test_crud_atomic_claiming_and_deduplication(self) -> None:
        repo = SqlAlertRepository(SqliteExecutor(":memory:"))
        try:
            rule = _sample_rule("r1", "2026-11-07T10:00:00+00:00")
            future_rule = _sample_rule("r2", "2026-11-07T15:00:00+00:00")
            repo.upsert_rule(rule)
            repo.upsert_rule(future_rule)

            due = repo.claim_due_rules(
                now_iso="2026-11-07T10:05:00+00:00",
                lock_until_iso="2026-11-07T10:10:00+00:00",
                worker_id="worker-a",
            )
            assert [r.id for r in due] == ["r1"]

            # Zweiter paralleler Worker darf dieselbe gesperrte Regel NICHT doppelt claimen
            second_claim = repo.claim_due_rules(
                now_iso="2026-11-07T10:06:00+00:00",
                lock_until_iso="2026-11-07T10:11:00+00:00",
                worker_id="worker-b",
            )
            assert second_claim == []

            repo.release_rule_lock("r1")

            items = [
                DiscoveredItem(fingerprint="fp1", title="Wohnung A", url="https://example.com/a"),
                DiscoveredItem(fingerprint="fp2", title="Wohnung B", url="https://example.com/b"),
            ]
            repo.record_seen_items("r1", items, "2026-11-07T10:05:00+00:00")
            assert repo.get_seen_fingerprints("r1") == {"fp1", "fp2"}

            ev = AlertEvent(
                id="ev1",
                rule_id="r1",
                rule_title=rule.title,
                detector_type=DetectorType.WEB_SEARCH,
                headline="2 neue Wohnungen",
                summary="Zwei Treffer gefunden",
                items=tuple(items),
                notified_channels=("email",),
                notification_succeeded=True,
                created_at="2026-11-07T10:05:00+00:00",
            )
            repo.save_event(ev)
            loaded_events = repo.list_events(rule_id="r1")
            assert len(loaded_events) == 1
            assert len(loaded_events[0].items) == 2

            assert repo.delete_event("ev1") is True
            assert repo.get_event("ev1") is None
            assert repo.delete_event("ev1") is False

            assert repo.clear_seen_items("r1") == 2
            assert repo.get_seen_fingerprints("r1") == set()

            repo.append_check_log(
                CheckLogEntry(
                    id="log1",
                    rule_id="r1",
                    outcome=CheckOutcome.TRIGGERED,
                    message="OK",
                    duration_ms=142,
                    created_at="2026-11-07T10:05:00+00:00",
                )
            )
            repo.append_check_log(
                CheckLogEntry(
                    id="log2",
                    rule_id="r1",
                    outcome=CheckOutcome.OK_NO_MATCH,
                    message="Latest R1",
                    duration_ms=90,
                    created_at="2026-11-07T10:10:00+00:00",
                )
            )
            repo.append_check_log(
                CheckLogEntry(
                    id="log3",
                    rule_id="r2",
                    outcome=CheckOutcome.OK_NO_MATCH,
                    message="R2 Log",
                    duration_ms=55,
                    created_at="2026-11-07T10:12:00+00:00",
                )
            )
            assert len(repo.list_check_logs("r1")) == 2
            grouped = repo.list_recent_check_logs_by_rule(per_rule_limit=1)
            assert [e.id for e in grouped["r1"]] == ["log2"]
            assert [e.id for e in grouped["r2"]] == ["log3"]

            assert repo.delete_rule("r1") is True
            assert repo.get_rule("r1") is None
        finally:
            repo.close()

    def test_turso_hrana_helpers(self) -> None:
        assert (
            normalize_turso_pipeline_url("libsql://alert-bot-hschenke.turso.io")
            == "https://alert-bot-hschenke.turso.io/v2/pipeline"
        )
        assert _encode_turso_arg(True) == {"type": "integer", "value": "1"}
        assert _encode_turso_arg(21.5) == {"type": "float", "value": 21.5}
        assert _encode_turso_arg(None) == {"type": "null"}
        assert _decode_turso_cell({"type": "integer", "value": "42"}) == 42
        assert _decode_turso_cell({"type": "float", "value": 19.8}) == 19.8

    def test_on_new_extreme_persistence_and_legacy_migration(self) -> None:
        executor = SqliteExecutor(":memory:")
        # Simuliere bestehende ältere Datenbank ohne Spalte last_triggered_value
        executor.execute(
            """
            CREATE TABLE alert_rules (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                user_prompt TEXT NOT NULL,
                detector_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                search_query TEXT NOT NULL DEFAULT '',
                target_url TEXT NOT NULL DEFAULT '',
                condition_description TEXT NOT NULL DEFAULT '',
                threshold_json TEXT NOT NULL DEFAULT '{}',
                trigger_mode TEXT NOT NULL DEFAULT 'on_state_change',
                check_interval_minutes INTEGER NOT NULL DEFAULT 30,
                cooldown_minutes INTEGER NOT NULL DEFAULT 180,
                notify_on_first_match INTEGER NOT NULL DEFAULT 1,
                notify_email TEXT NOT NULL DEFAULT '',
                channels_json TEXT NOT NULL DEFAULT '["email"]',
                last_checked_at TEXT NOT NULL DEFAULT '',
                next_check_at TEXT NOT NULL DEFAULT '',
                last_triggered_at TEXT NOT NULL DEFAULT '',
                last_condition_met INTEGER NOT NULL DEFAULT 0,
                last_value_text TEXT NOT NULL DEFAULT '',
                last_content_hash TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                total_triggers INTEGER NOT NULL DEFAULT 0,
                baseline_seeded INTEGER NOT NULL DEFAULT 0,
                locked_until TEXT NOT NULL DEFAULT '',
                locked_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        repo = SqlAlertRepository(executor)
        try:
            rule = AlertRule(
                id="r_ext",
                title="Frost Berlin",
                user_prompt="<= 0 °C",
                detector_type=DetectorType.WEATHER_THRESHOLD,
                threshold=ThresholdSpec(
                    location_name="Berlin",
                    target_value=0.0,
                    unit="°C",
                    extreme_step=0.5,
                ),
                trigger_mode=TriggerMode.ON_NEW_EXTREME,
                ai_tier=AiBrainTier.PAID,
                last_triggered_value=-1.5,
                created_at="2026-11-26T09:00:00+00:00",
                updated_at="2026-11-26T09:00:00+00:00",
            )
            repo.upsert_rule(rule)
            loaded = repo.get_rule("r_ext")
            assert loaded is not None
            assert loaded.trigger_mode == TriggerMode.ON_NEW_EXTREME
            assert loaded.threshold.extreme_step == 0.5
            assert loaded.last_triggered_value == -1.5
            assert loaded.ai_tier == AiBrainTier.PAID
        finally:
            repo.close()

    def test_migrates_legacy_ai_tiers_and_maps_legacy_rows_safely(self) -> None:
        from src.storage.row_mappers import map_row_to_rule

        executor = SqliteExecutor(":memory:")
        repo = SqlAlertRepository(executor)
        try:
            for rule_id, legacy_tier in (
                ("r_fast", "fast"),
                ("r_std", "standard"),
                ("r_deep", "deep"),
                ("r_free", "free"),
                ("r_paid", "paid"),
            ):
                executor.execute(
                    """
                    INSERT INTO alert_rules (
                        id, title, user_prompt, detector_type, ai_tier, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rule_id,
                        f"Rule {rule_id}",
                        "Test prompt",
                        DetectorType.WEB_SEARCH.value,
                        legacy_tier,
                        "2026-11-26T09:00:00+00:00",
                        "2026-11-26T09:00:00+00:00",
                    ),
                )

            # Idempotente Migration ausführen (wie beim App-/Worker-Start)
            repo.initialize_schema()
            repo.initialize_schema()

            assert repo.get_rule("r_fast").ai_tier == AiBrainTier.FREE  # type: ignore[union-attr]
            assert repo.get_rule("r_std").ai_tier == AiBrainTier.PAID  # type: ignore[union-attr]
            assert repo.get_rule("r_deep").ai_tier == AiBrainTier.PAID  # type: ignore[union-attr]
            assert repo.get_rule("r_free").ai_tier == AiBrainTier.FREE  # type: ignore[union-attr]
            assert repo.get_rule("r_paid").ai_tier == AiBrainTier.PAID  # type: ignore[union-attr]

            # Direktes Row-Mapping von unmigrierten Legacy-Strings & Fallback
            base_row = {
                "id": "r_map",
                "title": "Mapper Test",
                "user_prompt": "Test",
                "detector_type": "web_search",
            }
            assert map_row_to_rule({**base_row, "ai_tier": "fast"}).ai_tier == AiBrainTier.FREE
            assert map_row_to_rule({**base_row, "ai_tier": "standard"}).ai_tier == AiBrainTier.PAID
            assert map_row_to_rule({**base_row, "ai_tier": "deep"}).ai_tier == AiBrainTier.PAID
            assert map_row_to_rule({**base_row, "ai_tier": "invalid"}).ai_tier == AiBrainTier.FREE
            assert map_row_to_rule({**base_row, "ai_tier": ""}).ai_tier == AiBrainTier.FREE
        finally:
            repo.close()

