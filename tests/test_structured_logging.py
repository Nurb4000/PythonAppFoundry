"""F7: structured logging helpers work and are wired behind a config flag."""
import json
import logging


class TestStructuredLogging:
    def test_config_disables_structured_logging_by_default(self, app):
        assert app.config['STRUCTURED_LOGGING'] is False

    def test_formatter_emits_json_with_extra_context(self):
        from app.services.structured_logging import StructuredFormatter

        record = logging.LogRecord(
            'platform.execution', logging.INFO, __file__, 1,
            'Script executed', (), None,
        )
        record.extra_data = {'module_id': 7, 'script': 'phase2'}
        data = json.loads(StructuredFormatter().format(record))
        assert data['level'] == 'INFO'
        assert data['message'] == 'Script executed'
        assert data['module_id'] == 7
        assert data['script'] == 'phase2'

    def test_log_helpers_include_structured_context(self, caplog):
        from app.services.structured_logging import log_execution, log_webhook

        with caplog.at_level(logging.INFO):
            log_execution('phase2', 7, 12, 'success', user_id=3)
            log_webhook('phase2-hook', 128, 'success', 25)

        execution = next(r for r in caplog.records
                         if r.name == 'platform.execution')
        webhook = next(r for r in caplog.records if r.name == 'platform.webhook')
        assert execution.extra_data['module_id'] == 7
        assert execution.extra_data['user_id'] == 3
        assert webhook.extra_data['webhook'] == 'phase2-hook'
        assert webhook.extra_data['payload_size'] == 128

    def test_setup_writes_json_file_and_restores_root_logger(self, tmp_path):
        from types import SimpleNamespace
        from app.services.structured_logging import setup_structured_logging

        root = logging.getLogger()
        old_handlers = root.handlers[:]
        old_level = root.level
        try:
            console = logging.StreamHandler()
            root.addHandler(console)
            setup_structured_logging(SimpleNamespace(instance_path=str(tmp_path)))
            logging.getLogger('platform.execution').info(
                'hello', extra={'extra_data': {'module_id': 9}},
            )
            lines = (tmp_path / 'logs' / 'platform.log').read_text().splitlines()
            assert json.loads(lines[-1])['module_id'] == 9
        finally:
            for handler in root.handlers[:]:
                if handler not in old_handlers:
                    handler.close()
            root.handlers = old_handlers
            root.setLevel(old_level)
